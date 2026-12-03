#!/usr/bin/env bash
# T7 live demo helper (JIANG JUNXI). Run from pal_code/:  ./jj_demo.sh <command>
#
#   check        pre-demo checks: AWS login, current IP admitted, RDS, schedule, image, running tasks
#   allow-ip     admit the current public IP on port 8080 of the API security group (asks first)
#   api-up       start the cloud API (desired count 1), print its URL, wait for /health 200
#   batch        start one cloud batch run (returns at once; the run takes ~2.5 min)
#   batch-wait   wait for the last batch run, print its log line and the RDS self-check
#   whatif [URL] store 44 PRODUCE: plan and promotion 300 (default URL: the cloud API started by api-up)
#   api-down     stop the cloud API (desired count 0)
#   local        local fallback: API on http://127.0.0.1:8080 in Docker + one batch dry-run
#   local-down   stop the local API container
set -euo pipefail
export AWS_REGION=ap-southeast-2 AWS_PAGER=""
CLUSTER=pal-t7
SUBNETS="${SUBNETS:?set to your subnet ids, comma-separated}"
TASK_SG="${TASK_SG:?set to the batch task security group id}"
API_SG="${API_SG:?set to the API security group id}"
RDS_SG="${RDS_SG:?set to the RDS security group id}"
STATE=/tmp/t7_demo_state
PY=.venv/bin/python
mkdir -p "$STATE"
say() { printf '\n== %s\n' "$*"; }
myip() { curl -s -m 5 https://checkip.amazonaws.com; }

api_url() {
  local t eni ip
  t=$(aws ecs list-tasks --cluster $CLUSTER --service-name pal-t7-api --desired-status RUNNING --query 'taskArns[0]' --output text)
  [ "$t" = "None" ] && { echo ""; return; }
  eni=$(aws ecs describe-tasks --cluster $CLUSTER --tasks "$t" --query 'tasks[0].attachments[0].details[?name==`networkInterfaceId`].value|[0]' --output text)
  ip=$(aws ec2 describe-network-interfaces --network-interface-ids "$eni" --query 'NetworkInterfaces[0].Association.PublicIp' --output text 2>/dev/null || true)
  [ -n "$ip" ] && [ "$ip" != "None" ] && echo "http://$ip:8080" || echo ""
}

case "${1:-}" in
  check)
    say "AWS identity"; aws sts get-caller-identity --query '[Account,Arn]' --output text
    ip=$(myip); say "current public IP: $ip"
    api_ok=$(aws ec2 describe-security-groups --group-ids $API_SG --query "SecurityGroups[0].IpPermissions[?FromPort==\`8080\`].IpRanges[].CidrIp" --output text | tr '\t' '\n' | grep -c "^$ip/32$" || true)
    rds_ok=$(aws ec2 describe-security-groups --group-ids $RDS_SG --query "SecurityGroups[0].IpPermissions[?FromPort==\`3306\`].IpRanges[].CidrIp" --output text | tr '\t' '\n' | grep -c "^$ip/32$" || true)
    echo "  API port 8080 admits this IP: $([ "$api_ok" -gt 0 ] && echo yes || echo 'NO -> ./jj_demo.sh allow-ip')"
    echo "  RDS 3306 admits this IP (only for the laptop's RDS check): $([ "$rds_ok" -gt 0 ] && echo yes || echo 'no (batch-wait skips the RDS query)')"
    say "RDS"; aws rds describe-db-instances --db-instance-identifier pal-store-sales-dw --query 'DBInstances[0].[DBInstanceStatus,EngineVersion]' --output text
    say "schedule"; aws scheduler get-schedule --name pal-t7-daily-batch --query '[State,ScheduleExpression,ScheduleExpressionTimezone]' --output text
    say "image in ECR"; aws ecr describe-images --repository-name pal-t7-serve --image-ids imageTag=017ad32 --query 'imageDetails[0].[imageTags[0],imagePushedAt]' --output text
    say "running tasks in $CLUSTER"; aws ecs list-tasks --cluster $CLUSTER --desired-status RUNNING --query 'length(taskArns)' --output text
    say "API service desired count"; aws ecs describe-services --cluster $CLUSTER --services pal-t7-api --query 'services[0].desiredCount' --output text
    ;;
  allow-ip)
    ip=$(myip)
    read -r -p "Add $ip/32 on port 8080 to pal-t7-api-sg? [y/N] " ans
    [ "$ans" = "y" ] || { echo "nothing changed"; exit 0; }
    aws ec2 authorize-security-group-ingress --group-id $API_SG --ip-permissions "IpProtocol=tcp,FromPort=8080,ToPort=8080,IpRanges=[{CidrIp=$ip/32,Description=JJ-demo}]" --query Return --output text
    ;;
  api-up)
    aws ecs update-service --cluster $CLUSTER --service pal-t7-api --desired-count 1 --query 'service.desiredCount' --output text >/dev/null
    say "starting the API task (about 1 min)"
    url=""; for _ in $(seq 1 40); do url=$(api_url); [ -n "$url" ] && break; sleep 5; done
    [ -z "$url" ] && { echo "no running task yet; rerun ./jj_demo.sh api-up"; exit 1; }
    echo "$url" > "$STATE/api_url"; echo "  API: $url   Swagger: $url/docs"
    code=000; for _ in $(seq 1 40); do code=$(curl -s -m 3 -o /dev/null -w '%{http_code}' "$url/health" || true); [ "$code" = "200" ] && break; sleep 3; done
    echo "  /health HTTP $code"; [ "$code" = "200" ] && curl -s "$url/health" && echo
    ;;
  batch)
    t=$(aws ecs run-task --cluster $CLUSTER --launch-type FARGATE --task-definition pal-t7-batch:1 --started-by jj-demo \
        --network-configuration "awsvpcConfiguration={subnets=[$SUBNETS],securityGroups=[$TASK_SG],assignPublicIp=ENABLED}" \
        --query 'tasks[0].taskArn' --output text)
    echo "$t" > "$STATE/batch_task"
    say "batch task started: ${t##*/}  (Fargate ARM64, 1 vCPU / 6 GB; ~2.5 min)"
    ;;
  batch-wait)
    t=$(cat "$STATE/batch_task"); id=${t##*/}
    say "waiting for task $id"
    aws ecs wait tasks-stopped --cluster $CLUSTER --tasks "$t"
    aws ecs describe-tasks --cluster $CLUSTER --tasks "$t" --query 'tasks[0].{exit:containers[0].exitCode,started:startedAt,stopped:stoppedAt}' --output table
    say "log line (CloudWatch /ecs/pal-t7)"
    aws logs get-log-events --log-group-name /ecs/pal-t7 --log-stream-name "batch/batch/$id" --query 'events[].message' --output text | tr '\t' '\n' | grep '^{' | \
      $PY -c 'import json,sys; d=json.loads(sys.stdin.readline()); [print(f"  {k:22s} {d.get(k)}") for k in ("run_id","model_name","origin","rows_read","rows_deleted","rows_written","runtime_s","source","target","fallback","status","log_s3")]'
    say "RDS self-check (fact_forecast)"
    $PY jj_rds_check.py || echo "  (RDS not reachable from this IP: show the log line above instead)"
    ;;
  whatif)
    url=${2:-$(cat "$STATE/api_url" 2>/dev/null || true)}
    [ -z "$url" ] && { echo "no API URL: run ./jj_demo.sh api-up or pass a URL"; exit 1; }
    for body in '{"store_nbr":44,"family":"PRODUCE","origin":"2017-08-16"}' '{"store_nbr":44,"family":"PRODUCE","origin":"2017-08-16","onpromotion":300}'; do
      say "POST $url/api/v1/favorita/forecast  $body"
      curl -s -X POST -H 'Content-Type: application/json' -d "$body" "$url/api/v1/favorita/forecast" | $PY -c '
import json, sys
r = json.load(sys.stdin)
print("  run_id %s  promotion %s  server %s ms" % (r["run_id"], r["promotion"], r["latency_ms"]))
print("  date        h  promo        q10        q50        q90")
for d in r["forecast"]:
    print("  %s %2d %6d %10.1f %10.1f %10.1f" % (d["date"], d["h"], d["onpromotion"], d["q10"], d["q50"], d["q90"]))
print("  16-day orders: " + "   ".join("%s (%s) %s" % (o["scenario"], o["order_at"], format(round(o["order_qty"]), ",")) for o in r["orders"]))'
    done
    ;;
  api-down)
    aws ecs update-service --cluster $CLUSTER --service pal-t7-api --desired-count 0 --query 'service.desiredCount' --output text
    rm -f "$STATE/api_url"; echo "API desired count 0"
    ;;
  local)
    # batch first, API after: at Docker Desktop's ~4 GB both at once OOM-killed the API (exit 137); fine at 8 GB
    docker rm -f t7-api >/dev/null 2>&1 || true
    say "local batch (Docker); with .env -> local MySQL write, else parquet dry-run"
    if [ -f .env ]; then
      docker run --rm --env-file .env -e DB_HOST=host.docker.internal pal-t7-serve:local
    else
      docker run --rm pal-t7-serve:local python -m src.serve.batch_job --source parquet --dry-run
    fi
    say "local fallback API (Docker, port 8080)"
    docker run -d --name t7-api -p 8080:8080 pal-t7-serve:local uvicorn src.serve.api:app --host 0.0.0.0 --port 8080 >/dev/null
    code=000; for _ in $(seq 1 40); do code=$(curl -s -m 3 -o /dev/null -w '%{http_code}' http://127.0.0.1:8080/health || true); [ "$code" = "200" ] && break; sleep 2; done
    echo "  http://127.0.0.1:8080  /health HTTP $code   (./jj_demo.sh whatif http://127.0.0.1:8080)"
    ;;
  local-down)
    docker rm -f t7-api
    ;;
  *)
    sed -n '2,13p' "$0"; exit 1 ;;
esac
