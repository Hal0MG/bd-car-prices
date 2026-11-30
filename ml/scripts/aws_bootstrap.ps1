<#
.SYNOPSIS
One-time AWS setup for the price API. After this, GitHub Actions deploys on every push to main.

.DESCRIPTION
Run from anywhere after signing in to AWS (aws configure sso / aws login / aws configure) and to
GitHub (gh auth login). It:
  1. checks both sign-ins,
  2. deploys infra/aws/bootstrap.yaml (OIDC provider, deploy role, ECR repository, artifact bucket,
     Lambda execution role, optional budget),
  3. uploads one trained model artifact folder to s3://<bucket>/artifacts/<version>/,
  4. sets the GitHub repository variables the deploy workflow reads,
  5. with -RunDeploy, starts the deploy workflow on main.
Every step can be rerun: the stack update is a no-op when nothing changed, the upload is a sync and
the variables are overwritten with the same values. No account ids, keys or emails are stored in
the repository; the only secret-free values written to GitHub are ARNs, names and the region.

.EXAMPLE
.\ml\scripts\aws_bootstrap.ps1 -ArtifactDir ..\bd-car-prices-mlops\ml\artifacts\20261122-204832-906841 -BudgetEmail you@example.com -RunDeploy
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [string]$ArtifactDir,
    [string]$BudgetEmail = "",
    [string]$Region = "us-east-1",
    [string]$StackName = "shotti-bootstrap",
    [string]$GitHubRepo = "Hal0MG/bd-car-prices",
    [string]$AwsProfile = "",
    [switch]$SkipGitHubVariables,
    [switch]$RunDeploy
)

$ErrorActionPreference = "Stop"
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
$Template = Join-Path $RepoRoot "infra\aws\bootstrap.yaml"
$GitHubIssuer = "token.actions.githubusercontent.com"

function Invoke-Aws {
    # Runs the AWS CLI and stops on a non-zero exit code. Returns trimmed text output.
    $cliArgs = @($args) + @("--region", $Region)
    if ($AwsProfile) { $cliArgs += @("--profile", $AwsProfile) }
    $out = & aws @cliArgs
    if ($LASTEXITCODE -ne 0) { throw "aws $($args -join ' ') failed with exit code $LASTEXITCODE" }
    if ($null -eq $out) { return "" }
    return (($out | Out-String).Trim())
}

function Invoke-Gh {
    $out = & gh @args
    if ($LASTEXITCODE -ne 0) { throw "gh $($args -join ' ') failed with exit code $LASTEXITCODE" }
    if ($null -eq $out) { return "" }
    return (($out | Out-String).Trim())
}

function Test-Native {
    # True when the command exits 0. Output and errors are discarded. Windows PowerShell 5.1 turns
    # redirected stderr into errors, which "Stop" would make fatal, so relax it for this call only.
    $exe, $rest = $args
    $rest = @($rest | Where-Object { $null -ne $_ })
    $saved = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try { & $exe @rest *> $null } catch { }
    $code = $LASTEXITCODE
    $ErrorActionPreference = $saved
    return ($code -eq 0)
}

function Get-StackOutput([string]$Key) {
    $value = Invoke-Aws cloudformation describe-stacks --stack-name $StackName `
        --query "Stacks[0].Outputs[?OutputKey=='$Key'].OutputValue" --output text
    if (-not $value -or $value -eq "None") { throw "Stack $StackName has no output $Key" }
    return $value
}

# --- 0. Tools and inputs -------------------------------------------------------------------------
# gh is always needed: the OIDC subject prefix comes from the GitHub API.
foreach ($tool in @("aws", "gh")) {
    if (-not (Get-Command $tool -ErrorAction SilentlyContinue)) { throw "$tool is not on PATH. See ml/docs/AWS.md." }
}
if (-not (Test-Path $Template)) { throw "Template not found: $Template" }

$ArtifactDir = (Resolve-Path $ArtifactDir).Path
foreach ($f in @("metadata.json", "metrics.json", "model.txt", "difficulty.txt", "training_summary.json")) {
    if (-not (Test-Path (Join-Path $ArtifactDir $f))) { throw "$ArtifactDir is not a model artifact: $f is missing" }
}
# Read two top-level fields by pattern: ConvertFrom-Json in Windows PowerShell refuses the file,
# because the category lists hold names that differ only by case.
$MetadataText = Get-Content -Raw -Encoding UTF8 (Join-Path $ArtifactDir "metadata.json")
$Version = if ($MetadataText -match '(?m)^\s*"version":\s*"([^"]+)"') { $Matches[1] } else { Split-Path $ArtifactDir -Leaf }
if ($Version -notmatch '^[A-Za-z0-9._-]+$') { throw "Artifact version '$Version' has unexpected characters" }
if ($MetadataText -match '(?m)^\s*"git_dirty":\s*true') { Write-Warning "Artifact $Version was trained from uncommitted code (git_dirty)." }

# --- 1. Sign-ins --------------------------------------------------------------------------------
Write-Host "Checking AWS sign-in..."
$Account = Invoke-Aws sts get-caller-identity --query Account --output text
$Caller = Invoke-Aws sts get-caller-identity --query Arn --output text
Write-Host "  AWS account $Account as $Caller, region $Region"
Write-Host "Checking GitHub sign-in..."
if (-not (Test-Native gh auth status)) { throw "gh is not signed in. Run: gh auth login" }

# GitHub's OIDC subject for this repository. Repositories created after 15 July 2026 use the
# immutable form repo:OWNER@OWNER-ID/REPO@REPO-ID, so ask GitHub instead of building it from the name.
$SubjectPrefix = Invoke-Gh api "repos/$GitHubRepo/actions/oidc/customization/sub" --jq '.sub_claim_prefix'
$UsesDefaultSubject = Invoke-Gh api "repos/$GitHubRepo/actions/oidc/customization/sub" --jq '.use_default'
if ($UsesDefaultSubject -ne "true") {
    throw "$GitHubRepo uses a custom OIDC subject template; bootstrap.yaml expects the default (<prefix>:ref:refs/heads/main)."
}
if ($SubjectPrefix -notmatch '^repo:[A-Za-z0-9_.-]+(@[0-9]+)?/[A-Za-z0-9_.-]+(@[0-9]+)?$') {
    throw "Unexpected OIDC subject prefix from GitHub: '$SubjectPrefix'"
}
Write-Host "  OIDC subject the deploy role will trust: ${SubjectPrefix}:ref:refs/heads/main"

# --- 2. Bootstrap stack -------------------------------------------------------------------------
# An account holds one GitHub OIDC provider. Reuse one that exists, unless this stack created it
# (then keep passing the same value, or CloudFormation would delete the provider it owns).
$StackExists = (Test-Native aws cloudformation describe-stacks --stack-name $StackName --region $Region `
    $(if ($AwsProfile) { "--profile" }) $(if ($AwsProfile) { $AwsProfile }))

if ($StackExists) {
    $ExistingProvider = Invoke-Aws cloudformation describe-stacks --stack-name $StackName `
        --query "Stacks[0].Parameters[?ParameterKey=='ExistingOidcProviderArn'].ParameterValue" --output text
    if ($ExistingProvider -eq "None") { $ExistingProvider = "" }
    # Keep the budget as it is unless -BudgetEmail was given this time ("" removes it).
    if (-not $PSBoundParameters.ContainsKey("BudgetEmail")) {
        $BudgetEmail = Invoke-Aws cloudformation describe-stacks --stack-name $StackName `
            --query "Stacks[0].Parameters[?ParameterKey=='BudgetEmail'].ParameterValue" --output text
        if ($BudgetEmail -eq "None") { $BudgetEmail = "" }
    }
} else {
    $Providers = Invoke-Aws iam list-open-id-connect-providers --query "OpenIDConnectProviderList[].Arn" --output text
    $ExistingProvider = ($Providers -split "\s+" | Where-Object { $_ -like "*/$GitHubIssuer" } | Select-Object -First 1)
    if (-not $ExistingProvider) { $ExistingProvider = "" }
}
if ($ExistingProvider) { Write-Host "  Using the existing GitHub OIDC provider $ExistingProvider" }
else { Write-Host "  The stack creates (or keeps) its own GitHub OIDC provider" }

Write-Host "Deploying $StackName from infra/aws/bootstrap.yaml (a few minutes the first time)..."
$deployArgs = @(
    "cloudformation", "deploy",
    "--stack-name", $StackName,
    "--template-file", $Template,
    "--capabilities", "CAPABILITY_IAM",
    "--no-fail-on-empty-changeset",
    "--parameter-overrides",
    "GitHubSubjectPrefix=$SubjectPrefix",
    "ExistingOidcProviderArn=$ExistingProvider",
    "BudgetEmail=$BudgetEmail"
)
Invoke-Aws @deployArgs | Out-Null

$RoleArn = Get-StackOutput "DeployRoleArn"
$EcrUri = Get-StackOutput "EcrRepositoryUri"
$Bucket = Get-StackOutput "ArtifactBucketName"
Write-Host "  Deploy role:  $RoleArn"
Write-Host "  ECR:          $EcrUri"
Write-Host "  Bucket:       $Bucket"

# --- 3. Model artifact --------------------------------------------------------------------------
$Dest = "s3://$Bucket/artifacts/$Version/"
Write-Host "Uploading $ArtifactDir to $Dest..."
Invoke-Aws s3 sync $ArtifactDir $Dest --only-show-errors | Out-Null

# --- 4. GitHub repository variables -------------------------------------------------------------
$Variables = [ordered]@{
    AWS_DEPLOY_ROLE_ARN     = $RoleArn
    AWS_REGION              = $Region
    AWS_ECR_REPOSITORY_URI  = $EcrUri
    SHOTTI_ARTIFACT_BUCKET  = $Bucket
    SHOTTI_ARTIFACT_VERSION = $Version
}
if ($SkipGitHubVariables) {
    Write-Host "Skipping GitHub variables. Set these on $GitHubRepo by hand:"
    $Variables.GetEnumerator() | ForEach-Object { Write-Host "  $($_.Key) = $($_.Value)" }
} else {
    Write-Host "Setting repository variables on $GitHubRepo..."
    foreach ($entry in $Variables.GetEnumerator()) {
        Invoke-Gh variable set $entry.Key --repo $GitHubRepo --body $entry.Value | Out-Null
        Write-Host "  $($entry.Key) set"
    }
}

# --- 5. First deploy ----------------------------------------------------------------------------
if ($RunDeploy) {
    Write-Host "Starting the deploy workflow on main..."
    Invoke-Gh workflow run deploy.yml --repo $GitHubRepo --ref main | Out-Null
    Write-Host "  Started. Follow it with: gh run watch --repo $GitHubRepo"
} else {
    Write-Host "Done. The next push to main that touches ml/ or infra/aws/ deploys, or run:"
    Write-Host "  gh workflow run deploy.yml --repo $GitHubRepo --ref main"
}
