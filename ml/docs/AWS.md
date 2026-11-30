# Running the price API on AWS

This is how the price API (`shotti_ml.api`) is served from AWS Lambda behind a public URL, deployed by GitHub Actions. It has been live since 30 November 2026 in us-east-2: https://z6wrum5hf6rhtfd37zym3t7bxa0intmj.lambda-url.us-east-2.on.aws/health. Warm `/predict` calls take about 0.15 s from Texas. The account is on the AWS Free plan, and a budget alerts on usage before credits at $1 and at $5 a month.

## How it fits together

```
push to main (ml/** or infra/aws/**)
        |
GitHub Actions: .github/workflows/deploy.yml
  1. tests (same as ml.yml)
  2. OIDC token from GitHub -> STS -> short-lived credentials for the deploy role
  3. model artifact   s3://<bucket>/artifacts/<version>/ -> ml/artifacts/<version>/
  4. docker build     ml/Dockerfile with that artifact, smoke-tested on the runner
  5. docker push      ECR, tagged <git commit>-<model version>
  6. cloudformation   infra/aws/service.yaml with the new image
  7. smoke test       the live URL: /health 200, /predict prices the Axio, a bad body gets 422
        |
Lambda function (container image, x86_64, 1024 MB, 30 s timeout)
  Lambda Web Adapter extension -> uvicorn -> FastAPI on port 8000
        |
Function URL (public, CORS for https://hal0mg.github.io only)
```

**One image, two places.** `ml/Dockerfile` copies the [Lambda Web Adapter](https://github.com/aws/aws-lambda-web-adapter) (version 1.1.0) into `/opt/extensions`. On Lambda the adapter starts beside uvicorn, waits for `/health` to answer, then passes each Function URL request to port 8000 as plain HTTP. Outside Lambda nothing starts it, so `docker run -p 8000:8000` and the CI smoke test in `ml.yml` work as before. The app needs no Lambda handler code.

**Read-only file system.** Lambda runs the image as its own user, with everything outside `/tmp` read-only. The service writes nothing while serving: the models load from LightGBM text files, `PYTHONDONTWRITEBYTECODE=1` stops Python writing bytecode, and the API imports neither matplotlib nor MLflow (both create folders under the home directory when imported). A test checks that last point, and the function sets `HOME=/tmp` in case another library looks for a home folder. Served from an empty folder with an empty home folder on Windows, the real artifact answered `/health`, `/predict` and a 422 without creating a single file. That is evidence, not proof: the Linux image on Lambda has not been run.

**Cold starts.** Importing pandas, scikit-learn and LightGBM and loading the two models takes a few seconds. Lambda gives a function's init phase 10 seconds, so the image sets `AWS_LWA_ASYNC_INIT=true`: if init runs long, the adapter lets it finish during the first request instead of failing. The deploy smoke test retries `/health` for about a minute to allow for this.

## Security

Nothing in the repository or in GitHub holds an AWS key. GitHub Actions asks GitHub for a signed OIDC token and trades it with AWS STS for credentials that last one hour.

| Piece | What it may do |
|---|---|
| Deploy role (`bootstrap.yaml`) | Assumable only with a token whose subject is exactly `repo:Hal0MG@181517043/bd-car-prices@1436109990:ref:refs/heads/main`. GitHub uses this immutable form (owner and repository names plus their numeric IDs) for repositories created after 15 July 2026, which includes this one; the bootstrap script reads the prefix from `gh api repos/Hal0MG/bd-car-prices/actions/oidc/customization/sub`. Pushes to main and manual runs on main carry that subject; pull requests, other branches, tags and forks do not. It can push to the one ECR repository, read `artifacts/*` in the one bucket, change the one CloudFormation stack (`shotti-price-service`), manage the one Lambda function and its log group, and pass the one execution role to Lambda. Managing the function includes `lambda:AddPermission` and `lambda:RemovePermission`, which CloudFormation needs for the Function URL permissions, so a run on main could change who may invoke the function. It cannot change the ECR repository policy. Two permissions are unscoped because AWS does not let you scope them, and both are read-only or token-only: `ecr:GetAuthorizationToken` and `logs:DescribeResourcePolicies`. |
| Lambda execution role | Writes its own log streams. Nothing else. |
| Artifact bucket | All four public-access blocks on, objects owned by the bucket owner, SSE-S3 encryption, versioning, plain HTTP refused. Old versions are deleted after 30 days. |
| ECR repository | Scan on push (basic scanning), immutable tags, keeps the last 5 images. Only the Lambda service can pull, and only for this function. |
| Function URL | Public (no sign-in), which is the point of a price API. Browsers may call it only from `https://hal0mg.github.io`. The resource policy allows invoking the function only through the URL, not through the Lambda API. |

`ml/tests/test_infra.py` reads both templates and the workflow and fails if any of this changes: a wider OIDC subject, a wildcard action, `iam:PassRole` on anything but the execution role, a public bucket, a different CORS origin.

A public URL can be called by anyone, as often as they like. Two things limit the cost of that: the optional $5 monthly budget, which emails when spend passes $4 or is forecast to pass $5, and the `ReservedConcurrency` parameter of `service.yaml`, which caps how many copies run at once. It is off by default because new AWS accounts often have an account-wide limit of 10 concurrent executions, and Lambda refuses to reserve any of those.

## What it costs

Prices for us-east-1 as published by AWS (Lambda, ECR, S3 and CloudWatch pricing pages), for x86 Lambda:

| Service | Price | This API |
|---|---|---|
| Lambda requests | $0.20 per million | Always-free allowance: 1 million a month |
| Lambda compute | $0.0000166667 per GB-second | Always-free allowance: 400,000 GB-seconds a month. A warm request takes well under a second at 1 GB; a cold start is several seconds, and since August 2025 Lambda bills the init phase too |
| Function URL | No charge beyond Lambda | |
| ECR storage | $0.10 per GB-month | Up to 5 images. Image size not measured (Docker is not installed on the machine this was written on); a slim Python image with pandas, scikit-learn and LightGBM is usually a few hundred MB compressed, and the images share most layers. Roughly 0.3 to 0.5 GB, so $0.03 to $0.05 a month |
| ECR to Lambda transfer | Free within a region | |
| S3 Standard | $0.023 per GB-month, $0.0004 per 1,000 GET | The artifact is 940 KB: under a cent |
| CloudWatch Logs | $0.50 per GB ingested, $0.03 per GB-month stored | Always-free allowance: 5 GB a month. Kept 14 days |
| Data out to the internet | First 100 GB a month free | A prediction is about 300 bytes |
| AWS Budgets | A cost budget with email alerts falls within the free budgets | |

**Example month:** 10,000 requests, a fifth of them cold starts at 8 seconds, the rest at 0.1 seconds, all at 1 GB: about 16,800 GB-seconds and 10,000 requests. That is 4% of the free compute allowance and 1% of the free requests, so Lambda costs nothing. Without the free allowance it would be about $0.28 of compute and $0.002 of requests. With ECR and S3, the expected bill is under $0.10 a month.

Free-tier rules for new accounts changed in July 2025 (new accounts get credits and a free plan). The Lambda and CloudWatch allowances above are the always-free ones; check the account's Billing console for what applies.

## One-time setup

Done once, by hand, on the machine with the trained artifact.

1. **Install the AWS CLI v2** (`winget install Amazon.AWSCLI`) and check `gh auth status` shows you signed in to GitHub with access to the repository.
2. **Sign in to AWS** with an identity that can create IAM roles, an OIDC provider, an ECR repository, an S3 bucket and a budget (an administrator). Either `aws configure sso` (IAM Identity Center) or, on recent CLI versions, `aws login`. Don't create access keys for the root user. Check it with `aws sts get-caller-identity`.
3. **Run the bootstrap script** from the repository root, pointing it at the trained artifact:

   ```powershell
   .\ml\scripts\aws_bootstrap.ps1 -ArtifactDir <path to ml\artifacts\<version>> -BudgetEmail <your email> -RunDeploy
   ```

   It deploys `infra/aws/bootstrap.yaml` as the stack `shotti-bootstrap` in us-east-1 (`-Region` changes that), uploads the artifact to `s3://<bucket>/artifacts/<version>/`, sets five GitHub repository variables (`AWS_DEPLOY_ROLE_ARN`, `AWS_REGION`, `AWS_ECR_REPOSITORY_URI`, `SHOTTI_ARTIFACT_BUCKET`, `SHOTTI_ARTIFACT_VERSION`) and, with `-RunDeploy`, starts the deploy workflow. Leave out `-BudgetEmail` for no budget. If the account already has a GitHub OIDC provider, the script reuses it. Running it again is safe.
4. **Confirm the budget email.** AWS sends a confirmation to the address before alerts start.
5. **Watch the first deploy**: `gh run watch --repo Hal0MG/bd-car-prices`. The run summary shows the URL.

The deploy workflow must be on `main` before step 3's `-RunDeploy` can start it. Until the variables exist, the workflow skips with a notice and the repository stays green.

## Day to day

- **New code:** push to main. If `ml/` or `infra/aws/` changed, the workflow tests, builds, deploys and checks the live URL.
- **New model:** train it (`python -I -m shotti_ml.train`), then rerun the bootstrap script with `-ArtifactDir` set to the new folder. It uploads the folder and moves `SHOTTI_ARTIFACT_VERSION`; `-RunDeploy` ships it.
- **Logs:** `aws logs tail /aws/lambda/shotti-price-api --follow`.

## Rolling back

ECR keeps the last five images, each tagged `<commit>-<model version>`, so a new model on the same commit gets a new image.

- **Through git:** revert the commit on main and push. The workflow deploys the reverted code. This keeps the repository and AWS in step and is the normal route.
- **Straight to an older image**, for when main is broken and a fix will take time (needs your own AWS sign-in):

  ```powershell
  aws ecr describe-images --repository-name shotti-price-api --query "imageDetails[].[imageTags[0],imagePushedAt]" --output table
  aws cloudformation deploy --stack-name shotti-price-service --template-file infra/aws/service.yaml `
    --parameter-overrides ImageUri=<account>.dkr.ecr.us-east-1.amazonaws.com/shotti-price-api:<older tag>
  ```

  The next push to main deploys main again.
- **An older model:** set `SHOTTI_ARTIFACT_VERSION` back (`gh variable set SHOTTI_ARTIFACT_VERSION --body <version>`) and run the workflow (`gh workflow run deploy.yml --ref main`). Old artifacts stay in the bucket.
- **A failed first deploy** leaves the stack in `ROLLBACK_COMPLETE`, which CloudFormation cannot update. Delete it (`aws cloudformation delete-stack --stack-name shotti-price-service`) and rerun the workflow. The deploy role cannot delete stacks, on purpose.

## Tearing it down

In this order, with your own AWS sign-in (the service stack imports the execution role from the bootstrap stack, so it goes first):

```powershell
aws cloudformation delete-stack --stack-name shotti-price-service
aws cloudformation wait stack-delete-complete --stack-name shotti-price-service
aws cloudformation delete-stack --stack-name shotti-bootstrap
aws cloudformation wait stack-delete-complete --stack-name shotti-bootstrap
gh variable delete AWS_DEPLOY_ROLE_ARN --repo Hal0MG/bd-car-prices   # the workflow then skips again
```

Deleting the bootstrap stack removes the deploy role, the execution role, the ECR repository with its images, the budget and the OIDC provider (only if the stack created it). The artifact bucket is kept on purpose, so a mistaken delete cannot lose the models. To remove it, empty it in the S3 console (Empty also removes old versions), then delete it. Delete the other repository variables the same way as the first if you want them gone.

## What was checked, and what wasn't

Checked offline, on the machine this was written on:

- `cfn-lint` 1.61.0 on both templates: no errors or warnings.
- `actionlint` 1.7.12 on every workflow: clean.
- `ml/tests/test_infra.py`: 25 tests on the templates, the workflow and the Dockerfile, run with the rest of the suite in CI.
- The bootstrap script, run twice against stand-in `aws` and `gh` commands that record their arguments: the calls, their order and the rerun path are as described above.
- The adapter image tag `public.ecr.aws/awsguru/aws-lambda-adapter:1.1.0` exists in the public registry.

Not checked: anything against a real AWS account (that the deploy role's permissions are enough for CloudFormation to create every resource, the cold start time, the image size) and the Docker build itself, which only runs in CI.
