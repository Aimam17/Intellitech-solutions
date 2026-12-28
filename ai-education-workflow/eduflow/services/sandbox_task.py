"""``eduflow-sandbox``: the trusted wrapper inside the isolated ECS task.

It reads the run's input from S3, executes the student's program in a child process with an empty environment and
resource limits (``sandbox.execute``), and writes the raw outputs back. The expected results never enter this task.
"""

from __future__ import annotations

import json
import os


def main() -> None:
    import boto3

    from eduflow.services.sandbox import execute

    run_id = os.environ["EDUFLOW_SANDBOX_RUN_ID"]
    bucket = os.environ["EDUFLOW_S3_BUCKET"]
    kms = os.environ["EDUFLOW_S3_KMS_KEY_ID"]
    s3 = boto3.client("s3")
    data = json.loads(s3.get_object(Bucket=bucket, Key=f"sandbox/in/{run_id}.json")["Body"].read())
    raw = execute(data["code"], data["calls"], int(os.environ.get("EDUFLOW_CODE_TIMEOUT_SECONDS", "5")),
                  int(os.environ.get("EDUFLOW_CODE_MEMORY_MB", "256")))
    s3.put_object(Bucket=bucket, Key=f"sandbox/out/{run_id}.json", Body=json.dumps(raw).encode(),
                  ServerSideEncryption="aws:kms", SSEKMSKeyId=kms)
    s3.delete_object(Bucket=bucket, Key=f"sandbox/in/{run_id}.json")


if __name__ == "__main__":
    main()
