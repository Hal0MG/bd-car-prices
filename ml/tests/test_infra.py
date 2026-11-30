"""Checks on the AWS deployment files (infra/aws, the deploy workflow, the Dockerfile).

Nothing here talks to AWS. The templates are parsed as YAML, with CloudFormation's short tags
(!Ref, !Sub, !GetAtt, ...) turned into the long form, and the security properties that matter are
asserted directly: who can assume the deploy role, what it can do, and what is public.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

yaml = pytest.importorskip("yaml")

REPO = Path(__file__).resolve().parents[2]
INFRA = REPO / "infra" / "aws"
DEPLOY_WORKFLOW = REPO / ".github" / "workflows" / "deploy.yml"
DOCKERFILE = REPO / "ml" / "Dockerfile"


class CfnLoader(yaml.SafeLoader):
    """SafeLoader that reads CloudFormation short tags as {"Fn::X": value} / {"Ref": value}."""


def _cfn_tag(loader, tag_suffix, node):
    if isinstance(node, yaml.ScalarNode):
        value = loader.construct_scalar(node)
    elif isinstance(node, yaml.SequenceNode):
        value = loader.construct_sequence(node, deep=True)
    else:
        value = loader.construct_mapping(node, deep=True)
    if tag_suffix == "Ref":
        return {"Ref": value}
    if tag_suffix == "GetAtt" and isinstance(value, str):
        value = value.split(".", 1)
    return {f"Fn::{tag_suffix}": value}


CfnLoader.add_multi_constructor("!", _cfn_tag)


def load_template(name: str) -> dict:
    return yaml.load((INFRA / name).read_text(encoding="utf-8"), Loader=CfnLoader)


@pytest.fixture(scope="module")
def bootstrap() -> dict:
    return load_template("bootstrap.yaml")


@pytest.fixture(scope="module")
def service() -> dict:
    return load_template("service.yaml")


def resources_of(template: dict, kind: str) -> dict:
    return {name: r for name, r in template["Resources"].items() if r["Type"] == kind}


def statements(policy_document: dict) -> list[dict]:
    found = policy_document["Statement"]
    return found if isinstance(found, list) else [found]


def as_list(value) -> list:
    return value if isinstance(value, list) else [value]


def substitute(value, parameters: dict) -> str:
    """Resolve a plain string or {"Fn::Sub": "..."} using the template's parameter defaults."""
    if isinstance(value, dict) and "Fn::Sub" in value:
        text = value["Fn::Sub"]
        return re.sub(r"\$\{([A-Za-z0-9]+)\}", lambda m: str(parameters[m.group(1)]["Default"]), text)
    return value


def deploy_role(bootstrap: dict) -> dict:
    return bootstrap["Resources"]["DeployRole"]["Properties"]


def deploy_statements(bootstrap: dict) -> list[dict]:
    return [s for p in deploy_role(bootstrap)["Policies"] for s in statements(p["PolicyDocument"])]


# --- who can deploy ------------------------------------------------------------------------------


def test_deploy_role_trusts_only_this_repo_on_main(bootstrap):
    trust = statements(deploy_role(bootstrap)["AssumeRolePolicyDocument"])
    assert len(trust) == 1
    st = trust[0]
    assert st["Effect"] == "Allow"
    assert st["Action"] == "sts:AssumeRoleWithWebIdentity"
    assert set(st["Condition"]) == {"StringEquals"}, "no StringLike: the subject must match exactly"
    cond = st["Condition"]["StringEquals"]
    assert cond["token.actions.githubusercontent.com:aud"] == "sts.amazonaws.com"
    sub = substitute(cond["token.actions.githubusercontent.com:sub"], bootstrap["Parameters"])
    # The repository was created after 15 July 2026, so GitHub issues the immutable subject form
    # repo:OWNER@OWNER-ID/REPO@REPO-ID (gh api repos/Hal0MG/bd-car-prices/actions/oidc/customization/sub).
    assert sub == "repo:Hal0MG@181517043/bd-car-prices@1436109990:ref:refs/heads/main"
    assert "*" not in sub and "?" not in sub


def test_oidc_provider_is_githubs(bootstrap):
    provider = bootstrap["Resources"]["GitHubOidcProvider"]["Properties"]
    assert provider["Url"] == "https://token.actions.githubusercontent.com"
    assert provider["ClientIdList"] == ["sts.amazonaws.com"]


# --- what the deploy role can do -----------------------------------------------------------------


def test_deploy_role_has_no_wildcard_actions(bootstrap):
    for st in deploy_statements(bootstrap):
        assert st["Effect"] == "Allow"
        for action in as_list(st["Action"]):
            assert action != "*" and not action.endswith(":*"), action
            assert not action.startswith("iam:") or action == "iam:PassRole", action


# Actions IAM cannot scope to a resource. Both are read-only or only issue a registry login token.
UNSCOPABLE = {"ecr:GetAuthorizationToken", "logs:DescribeResourcePolicies"}


def test_only_unscopable_read_actions_have_an_unscoped_resource(bootstrap):
    for st in deploy_statements(bootstrap):
        if "*" in as_list(st["Resource"]):
            assert len(as_list(st["Action"])) == 1 and as_list(st["Action"])[0] in UNSCOPABLE, st


def test_deploy_role_cannot_rewrite_the_ecr_repository_policy(bootstrap):
    actions = {a for st in deploy_statements(bootstrap) for a in as_list(st["Action"])}
    assert "ecr:SetRepositoryPolicy" not in actions
    assert "ecr:DeleteRepositoryPolicy" not in actions


def test_pass_role_is_limited_to_the_lambda_execution_role(bootstrap):
    passes = [s for s in deploy_statements(bootstrap) if "iam:PassRole" in as_list(s["Action"])]
    assert len(passes) == 1
    st = passes[0]
    assert as_list(st["Action"]) == ["iam:PassRole"]
    assert st["Resource"] == {"Fn::GetAtt": ["LambdaExecutionRole", "Arn"]}
    assert st["Condition"]["StringEquals"]["iam:PassedToService"] == "lambda.amazonaws.com"


def test_lambda_and_cloudformation_actions_are_scoped_to_one_function_and_stack(bootstrap):
    params = bootstrap["Parameters"]
    for st in deploy_statements(bootstrap):
        actions = as_list(st["Action"])
        resources = [substitute(r, params) for r in as_list(st["Resource"])]
        if any(a.startswith("lambda:") for a in actions):
            assert resources and all(r.endswith(":function:shotti-price-api") or r.endswith(":function:shotti-price-api:*") for r in resources), resources
        if any(a.startswith("cloudformation:") for a in actions):
            assert resources and all(":stack/shotti-price-service/" in r for r in resources), resources


def test_ecr_push_is_limited_to_the_one_repository(bootstrap):
    for st in deploy_statements(bootstrap):
        if "ecr:PutImage" in as_list(st["Action"]):
            assert st["Resource"] == {"Fn::GetAtt": ["ImageRepository", "Arn"]}


def test_s3_access_is_read_only_on_the_artifact_prefix(bootstrap):
    s3_actions = {a for st in deploy_statements(bootstrap) for a in as_list(st["Action"]) if a.startswith("s3:")}
    assert s3_actions == {"s3:GetObject", "s3:ListBucket"}


def test_execution_role_can_only_write_logs(bootstrap):
    role = bootstrap["Resources"]["LambdaExecutionRole"]["Properties"]
    assert "ManagedPolicyArns" not in role
    principal = statements(role["AssumeRolePolicyDocument"])[0]["Principal"]
    assert principal == {"Service": "lambda.amazonaws.com"}
    actions = {a for p in role["Policies"] for st in statements(p["PolicyDocument"]) for a in as_list(st["Action"])}
    assert actions == {"logs:CreateLogStream", "logs:PutLogEvents"}


# --- storage ------------------------------------------------------------------------------------


def test_artifact_bucket_is_private_encrypted_and_versioned(bootstrap):
    bucket = bootstrap["Resources"]["ArtifactBucket"]["Properties"]
    assert bucket["PublicAccessBlockConfiguration"] == {
        "BlockPublicAcls": True,
        "BlockPublicPolicy": True,
        "IgnorePublicAcls": True,
        "RestrictPublicBuckets": True,
    }
    sse = bucket["BucketEncryption"]["ServerSideEncryptionConfiguration"][0]["ServerSideEncryptionByDefault"]
    assert sse["SSEAlgorithm"] in {"AES256", "aws:kms"}
    assert bucket["VersioningConfiguration"]["Status"] == "Enabled"
    assert bucket["OwnershipControls"]["Rules"][0]["ObjectOwnership"] == "BucketOwnerEnforced"


def test_bucket_policy_only_denies(bootstrap):
    policy = bootstrap["Resources"]["ArtifactBucketPolicy"]["Properties"]["PolicyDocument"]
    for st in statements(policy):
        assert st["Effect"] == "Deny", "the bucket policy must never grant access to anyone"


def test_ecr_repository_scans_and_keeps_five_images(bootstrap):
    import json

    repo = bootstrap["Resources"]["ImageRepository"]["Properties"]
    assert repo["ImageScanningConfiguration"]["ScanOnPush"] is True
    assert repo["ImageTagMutability"] == "IMMUTABLE"
    rules = json.loads(repo["LifecyclePolicy"]["LifecyclePolicyText"])["rules"]
    assert rules[0]["selection"]["countType"] == "imageCountMoreThan"
    assert rules[0]["selection"]["countNumber"] == 5
    pull = statements(repo["RepositoryPolicyText"])
    assert [s["Principal"] for s in pull] == [{"Service": "lambda.amazonaws.com"}]


def test_budget_is_optional_and_five_dollars(bootstrap):
    assert bootstrap["Parameters"]["BudgetEmail"]["Default"] == ""
    assert bootstrap["Parameters"]["BudgetLimitUsd"]["Default"] == 5
    assert bootstrap["Resources"]["MonthlyBudget"]["Condition"] == "CreateBudget"


def test_bootstrap_outputs(bootstrap):
    assert {"DeployRoleArn", "EcrRepositoryUri", "ArtifactBucketName"} <= set(bootstrap["Outputs"])


# --- the service --------------------------------------------------------------------------------


def test_function_shape(service):
    fn = service["Resources"]["Function"]["Properties"]
    assert fn["PackageType"] == "Image"
    assert fn["Architectures"] == ["x86_64"]
    assert fn["MemorySize"] == 1024
    assert fn["Timeout"] == 30
    assert fn["Code"] == {"ImageUri": {"Ref": "ImageUri"}}
    assert fn["Environment"]["Variables"]["HOME"] == "/tmp"


def test_function_url_cors_allows_only_the_site(service):
    url = service["Resources"]["FunctionUrl"]["Properties"]
    assert url["AuthType"] == "NONE"
    cors = url["Cors"]
    assert cors["AllowOrigins"] == [{"Ref": "AllowedOrigin"}]
    assert service["Parameters"]["AllowedOrigin"]["Default"] == "https://hal0mg.github.io"
    assert sorted(cors["AllowMethods"]) == ["GET", "POST"]


def test_public_invoke_permission_only_through_the_url(service):
    perms = resources_of(service, "AWS::Lambda::Permission")
    assert len(perms) == 2
    for p in perms.values():
        props = p["Properties"]
        if props["Action"] == "lambda:InvokeFunctionUrl":
            assert props["FunctionUrlAuthType"] == "NONE"
        else:
            assert props["Action"] == "lambda:InvokeFunction"
            assert props["InvokedViaFunctionUrl"] is True


def test_log_retention_is_14_days(service):
    logs = service["Resources"]["LogGroup"]["Properties"]
    assert logs["RetentionInDays"] == 14
    assert service["Resources"]["Function"]["Properties"]["LoggingConfig"] == {"LogGroup": {"Ref": "LogGroup"}}


def test_service_and_bootstrap_agree_on_names(bootstrap, service):
    assert service["Parameters"]["FunctionName"]["Default"] == bootstrap["Parameters"]["FunctionName"]["Default"]
    workflow = DEPLOY_WORKFLOW.read_text(encoding="utf-8")
    assert f"SERVICE_STACK: {bootstrap['Parameters']['ServiceStackName']['Default']}" in workflow
    assert f"BOOTSTRAP_STACK: {service['Parameters']['BootstrapStackName']['Default']}" in workflow


# --- the workflow and the image -----------------------------------------------------------------


def test_deploy_workflow_uses_oidc_and_no_stored_keys():
    text = DEPLOY_WORKFLOW.read_text(encoding="utf-8")
    wf = yaml.safe_load(text)
    assert wf["permissions"] == {"contents": "read"}
    jobs = wf["jobs"]
    assert jobs["deploy"]["permissions"]["id-token"] == "write"
    others = [name for name, job in jobs.items() if name != "deploy" and "id-token" in (job.get("permissions") or {})]
    assert others == []
    assert "aws-access-key-id" not in text and "secrets." not in text
    creds = [s for s in jobs["deploy"]["steps"] if "configure-aws-credentials" in s.get("uses", "")]
    assert len(creds) == 1
    assert re.search(r"@[0-9a-f]{40}\b", creds[0]["uses"]), "pin the credentials action to a commit"
    assert creds[0]["with"]["role-to-assume"] == "${{ vars.AWS_DEPLOY_ROLE_ARN }}"


def test_image_tag_names_the_commit_and_the_model():
    """A new model or a rollback on the same commit must build and push a new image, not reuse
    the commit's old one (tags are immutable and the push skips a tag that exists)."""
    text = DEPLOY_WORKFLOW.read_text(encoding="utf-8")
    assert 'echo "IMAGE_TAG=$GITHUB_SHA-$ARTIFACT_VERSION"' in text
    assert 'echo "IMAGE_URI=$ECR_REPOSITORY_URI:$GITHUB_SHA-$ARTIFACT_VERSION"' in text
    assert '"imageTag=$IMAGE_TAG"' in text
    assert "imageTag=$GITHUB_SHA\"" not in text


def test_deploy_workflow_skips_without_the_role_variable():
    wf = yaml.safe_load(DEPLOY_WORKFLOW.read_text(encoding="utf-8"))
    gate = wf["jobs"]["gate"]["steps"][0]
    assert gate["env"]["ROLE"] == "${{ vars.AWS_DEPLOY_ROLE_ARN }}"
    assert "::notice" in gate["run"]
    for name in ("test", "deploy"):
        assert wf["jobs"][name]["if"] == "needs.gate.outputs.enabled == 'true'"
    # PyYAML reads the bare key `on` as True.
    triggers = wf.get("on", wf.get(True))
    assert triggers["push"]["branches"] == ["main"]
    assert "workflow_dispatch" in triggers


def test_dockerfile_adds_a_pinned_lambda_adapter_on_the_uvicorn_port():
    text = DOCKERFILE.read_text(encoding="utf-8")
    m = re.search(r"COPY --from=public\.ecr\.aws/awsguru/aws-lambda-adapter:(\S+) /lambda-adapter /opt/extensions/lambda-adapter", text)
    assert m, "the adapter must be copied into /opt/extensions"
    assert re.fullmatch(r"\d+\.\d+\.\d+", m.group(1)), "pin a released version, not latest"
    port = re.search(r"AWS_LWA_PORT=(\d+)", text).group(1)
    assert f'"--port", "{port}"' in text
    assert "AWS_LWA_READINESS_CHECK_PATH=/health" in text
    assert "PYTHONDONTWRITEBYTECODE=1" in text


def test_serving_imports_nothing_that_writes_config_files():
    """Lambda's file system is read-only outside /tmp. matplotlib and MLflow create folders under
    HOME when imported, so the API must not import them (training and reports do, serving doesn't)."""
    import subprocess
    import sys

    code = "import sys, shotti_ml.api; print(','.join(sorted(m for m in ('matplotlib', 'mlflow') if m in sys.modules)))"
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert out.stdout.strip() == ""
