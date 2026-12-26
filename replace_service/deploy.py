#!/usr/bin/env python3
"""
Create or update the web endpoint behind the "Add this song instead" links.

Usage:
    python3 replace_service/deploy.py --server-role ROLE [--aws-profile NAME]

ROLE is the IAM role of the cron server. Writes replace-links.json to the current
directory; copy it to ~/.spotify-tools/ on the server. Needs the AWS CLI.
See README.md in this directory.
"""
import argparse
import json
import secrets
import subprocess
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
STACK = "song-of-the-day-links"
SECRET_PARAMETER = "/song-of-the-day/replace-link-secret"


def bundle_code() -> str:
    """Return the handler with replace_links.py inlined, as one source file."""
    links = (HERE.parent / "replace_links.py").read_text(encoding="utf-8")
    handler = (HERE / "handler.py").read_text(encoding="utf-8")
    import_line = "from replace_links import InvalidToken, read_token\n"
    assert import_line in handler
    return links + "\n\n" + handler.replace(import_line, "")


def allow(actions, resource):
    return {"Version": "2012-10-17", "Statement": [
        {"Effect": "Allow", "Action": actions, "Resource": resource}]}


def build_template(server_role: str) -> dict:
    queue_arn = {"Fn::GetAtt": ["Queue", "Arn"]}
    secret_arn = {"Fn::Sub": "arn:aws:ssm:${AWS::Region}:${AWS::AccountId}:parameter"
                             + SECRET_PARAMETER}

    def public_permission(action, **extra):
        # A public function URL needs both permissions, granted separately
        return {"Type": "AWS::Lambda::Permission", "Properties": {
            "FunctionName": {"Ref": "Function"}, "Principal": "*", "Action": action, **extra}}

    def policy(name, role, actions, resource):
        return {"Type": "AWS::IAM::RolePolicy", "Properties": {
            "PolicyName": f"{STACK}-{name}", "RoleName": role,
            "PolicyDocument": allow(actions, resource)}}

    return {
        "Description": "Web endpoint for Song of the Day replace links",
        "Resources": {
            "Queue": {"Type": "AWS::SQS::Queue", "Properties": {
                "VisibilityTimeout": 90, "MessageRetentionPeriod": 4 * 86400}},
            "FunctionRole": {"Type": "AWS::IAM::Role", "Properties": {
                "AssumeRolePolicyDocument": {"Version": "2012-10-17", "Statement": [{
                    "Effect": "Allow", "Action": "sts:AssumeRole",
                    "Principal": {"Service": "lambda.amazonaws.com"}}]},
                "ManagedPolicyArns": [
                    "arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole"]}},
            "FunctionQueuePolicy": policy(
                "send", {"Ref": "FunctionRole"}, "sqs:SendMessage", queue_arn),
            "FunctionSecretPolicy": policy(
                "secret", {"Ref": "FunctionRole"}, "ssm:GetParameter", secret_arn),
            "ServerQueuePolicy": policy(
                "receive", server_role, ["sqs:ReceiveMessage", "sqs:DeleteMessage"], queue_arn),
            "ServerSecretPolicy": policy(
                "server-secret", server_role, "ssm:GetParameter", secret_arn),
            "Function": {"Type": "AWS::Lambda::Function", "Properties": {
                "Runtime": "python3.13", "Handler": "index.handler", "Timeout": 10,
                "MemorySize": 256, "Role": {"Fn::GetAtt": ["FunctionRole", "Arn"]},
                "Code": {"ZipFile": bundle_code()},
                "Environment": {"Variables": {
                    "QUEUE_URL": {"Ref": "Queue"}, "SECRET_PARAMETER": SECRET_PARAMETER}}}},
            "Url": {"Type": "AWS::Lambda::Url", "Properties": {
                "TargetFunctionArn": {"Ref": "Function"}, "AuthType": "NONE"}},
            "UrlPermission": public_permission(
                "lambda:InvokeFunctionUrl", FunctionUrlAuthType="NONE"),
            "InvokePermission": public_permission(
                "lambda:InvokeFunction", InvokedViaFunctionUrl=True),
        },
        "Outputs": {
            "Url": {"Value": {"Fn::GetAtt": ["Url", "FunctionUrl"]}},
            "QueueUrl": {"Value": {"Ref": "Queue"}},
            "Region": {"Value": {"Ref": "AWS::Region"}},
        },
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--server-role", required=True)
    parser.add_argument("--aws-profile")
    args = parser.parse_args()

    def aws(*command, **kwargs):
        profile = ["--profile", args.aws_profile] if args.aws_profile else []
        return subprocess.run(["aws", *command, *profile], text=True, **kwargs)

    # The secret goes in through a file so it never shows up in a process list
    exists = aws("ssm", "get-parameter", "--name", SECRET_PARAMETER,
                 capture_output=True).returncode == 0
    with tempfile.TemporaryDirectory() as tmp:
        if not exists:
            secret_file = Path(tmp) / "secret.json"
            secret_file.touch(mode=0o600)
            secret_file.write_text(json.dumps({
                "Name": SECRET_PARAMETER, "Type": "SecureString",
                "Value": secrets.token_urlsafe(32)}))
            aws("ssm", "put-parameter", "--cli-input-json", f"file://{secret_file}",
                check=True, stdout=subprocess.DEVNULL)
        template = Path(tmp) / "template.json"
        template.write_text(json.dumps(build_template(args.server_role)))
        aws("cloudformation", "deploy", "--stack-name", STACK, "--template-file",
            str(template), "--capabilities", "CAPABILITY_IAM",
            "--no-fail-on-empty-changeset", check=True)

    outputs = json.loads(aws(
        "cloudformation", "describe-stacks", "--stack-name", STACK, "--query",
        "Stacks[0].Outputs", "--output", "json", check=True, capture_output=True).stdout)
    values = {o["OutputKey"]: o["OutputValue"] for o in outputs}
    Path("replace-links.json").write_text(json.dumps({
        "url": values["Url"], "queue_url": values["QueueUrl"],
        "region": values["Region"], "secret_parameter": SECRET_PARAMETER}, indent=2) + "\n")
    print("Wrote replace-links.json. Copy it to ~/.spotify-tools/ on the server.")


if __name__ == "__main__":
    main()
