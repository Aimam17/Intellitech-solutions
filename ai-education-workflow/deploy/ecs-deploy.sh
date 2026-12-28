#!/usr/bin/env bash
# Release an image to ECS: register new task-definition revisions that point at IMAGE, run database migrations as
# a one-off task (stop on failure), then roll the api, management, worker and scheduler services and wait until they
# are stable. The code-sandbox task definition is registered too; the worker starts it by family (latest revision).
# The services' deployment circuit breaker rolls back automatically if new tasks fail their health checks.
#
#   IMAGE=<account>.dkr.ecr.<region>.amazonaws.com/eduflow-production:<sha> \
#   NAME=eduflow-production SUBNETS=subnet-a,subnet-b SECURITY_GROUP=sg-123 deploy/ecs-deploy.sh
set -euo pipefail

: "${IMAGE:?IMAGE is required}"
: "${NAME:?NAME is required (e.g. eduflow-production)}"
: "${SUBNETS:?SUBNETS is required (comma separated private subnet ids)}"
: "${SECURITY_GROUP:?SECURITY_GROUP is required (task security group id)}"
CLUSTER="${CLUSTER:-$NAME}"

register() {
  local role="$1" current
  current=$(aws ecs describe-task-definition --task-definition "$NAME-$role" --query taskDefinition --output json)
  jq --arg image "$IMAGE" '
      .containerDefinitions[0].image = $image
      | del(.taskDefinitionArn, .revision, .status, .requiresAttributes, .compatibilities, .registeredAt, .registeredBy, .deregisteredAt)' \
      <<<"$current" > "/tmp/td-$role.json"
  aws ecs register-task-definition --cli-input-json "file:///tmp/td-$role.json" \
      --query taskDefinition.taskDefinitionArn --output text
}

echo "== registering task definitions for $IMAGE"
declare -A ARN
for role in migrate api management worker scheduler sandbox; do
  ARN[$role]=$(register "$role")
  echo "   $role -> ${ARN[$role]}"
done

echo "== running migrations"
network="awsvpcConfiguration={subnets=[$SUBNETS],securityGroups=[$SECURITY_GROUP],assignPublicIp=DISABLED}"
task=$(aws ecs run-task --cluster "$CLUSTER" --launch-type FARGATE --task-definition "${ARN[migrate]}" \
        --network-configuration "$network" --started-by "github-deploy" --query 'tasks[0].taskArn' --output text)
if [[ -z "$task" || "$task" == "None" ]]; then
  echo "could not start the migration task" >&2
  exit 1
fi
aws ecs wait tasks-stopped --cluster "$CLUSTER" --tasks "$task"
code=$(aws ecs describe-tasks --cluster "$CLUSTER" --tasks "$task" --query 'tasks[0].containers[0].exitCode' --output text)
reason=$(aws ecs describe-tasks --cluster "$CLUSTER" --tasks "$task" --query 'tasks[0].stoppedReason' --output text)
echo "   migration task exit code: $code ($reason)"
if [[ "$code" != "0" ]]; then
  echo "migrations failed; services were not updated" >&2
  exit 1
fi

echo "== updating services"
for role in api management worker scheduler; do
  aws ecs update-service --cluster "$CLUSTER" --service "$role" --task-definition "${ARN[$role]}" \
      --query 'service.serviceName' --output text >/dev/null
done
aws ecs wait services-stable --cluster "$CLUSTER" --services api management worker scheduler
echo "== released $IMAGE"
