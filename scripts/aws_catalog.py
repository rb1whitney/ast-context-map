#!/usr/bin/env python3
"""Read-only AWS inventory and Graphify topology builder for an EKS platform.

AWS has no free equivalent of `gcloud asset list --content-type=resource` that returns
relationships (AWS Config bills per configuration item), so this walks `describe-*` and
`list-*` APIs and derives edges from the returned IDs. Secret values are never requested.
Coverage is limited to the services in COMMANDS for one region (plus global IAM).
"""

from __future__ import annotations

import argparse
import fnmatch
import json
import logging
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parent))
from k8s_graphify_extract import SecretLeakError, write_graph_atomic  # noqa: E402
from safe_io import clean_tree  # noqa: E402

logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
logger = logging.getLogger("aws_catalog")

DROP_KEYS = {"certificateauthority", "userdata", "configurationvalues", "secretstring", "secretbinary"}
SENSITIVE_TAG_TOKENS = ("secret", "password", "token", "credential", "privatekey")

# snapshot key -> argv (without the leading "aws"); the response list is picked by RESPONSE_KEYS
COMMANDS: Dict[str, List[str]] = {
    "vpcs": ["ec2", "describe-vpcs"],
    "subnets": ["ec2", "describe-subnets"],
    "nat_gateways": ["ec2", "describe-nat-gateways"],
    "internet_gateways": ["ec2", "describe-internet-gateways"],
    "route_tables": ["ec2", "describe-route-tables"],
    "security_groups": ["ec2", "describe-security-groups"],
    "instances": ["ec2", "describe-instances"],
    "volumes": ["ec2", "describe-volumes"],
    "load_balancers": ["elbv2", "describe-load-balancers"],
    "target_groups": ["elbv2", "describe-target-groups"],
    "roles": ["iam", "list-roles"],
    "ecr_repositories": ["ecr", "describe-repositories"],
    "secrets": ["secretsmanager", "list-secrets"],
    "log_groups": ["logs", "describe-log-groups"],
    "addresses": ["ec2", "describe-addresses"],
    "kms_aliases": ["kms", "list-aliases"],
    "oidc_providers": ["iam", "list-open-id-connect-providers"],
    "metric_filters": ["logs", "describe-metric-filters"],
    "alarms": ["cloudwatch", "describe-alarms"],
    "dashboards": ["cloudwatch", "list-dashboards"],
    "topics": ["sns", "list-topics"],
    "subscriptions": ["sns", "list-subscriptions"],
    "flow_logs": ["ec2", "describe-flow-logs"],
}
RESPONSE_KEYS = {
    "vpcs": "Vpcs", "subnets": "Subnets", "nat_gateways": "NatGateways",
    "internet_gateways": "InternetGateways", "route_tables": "RouteTables",
    "security_groups": "SecurityGroups", "volumes": "Volumes", "load_balancers": "LoadBalancers",
    "target_groups": "TargetGroups", "roles": "Roles", "ecr_repositories": "repositories",
    "secrets": "SecretList", "log_groups": "logGroups", "addresses": "Addresses",
    "kms_aliases": "Aliases", "oidc_providers": "OpenIDConnectProviderList",
    "metric_filters": "metricFilters", "alarms": "MetricAlarms", "dashboards": "DashboardEntries",
    "topics": "Topics", "subscriptions": "Subscriptions", "flow_logs": "FlowLogs",
}

# policy documents hold no secrets; these are the only get-* calls permitted
ALLOWED_READS = (
    ["sts", "get-caller-identity"],
    ["iam", "get-policy"],
    ["iam", "get-policy-version"],
    ["iam", "get-role-policy"],
)

Runner = Callable[[List[str]], Dict[str, Any]]


def is_read_only(args: Sequence[str]) -> bool:
    """Allow describe-*/list-* calls plus the named reads; attribute reads can return user data."""
    if list(args[:2]) in ALLOWED_READS:
        return True
    if len(args) < 2:
        return False
    verb = args[1]
    return (verb.startswith("describe-") or verb.startswith("list-")) and not verb.endswith("-attribute")


def make_runner(region: str, profile: Optional[str] = None) -> Runner:
    def run(args: List[str]) -> Dict[str, Any]:
        if not is_read_only(args):
            raise ValueError(f"refusing non read-only call: {' '.join(args)}")
        cmd = ["aws", *args, "--region", region, "--output", "json"]
        if profile:
            cmd += ["--profile", profile]
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=120)
        if proc.returncode != 0:
            raise RuntimeError(proc.stderr.strip())
        return json.loads(proc.stdout or "{}")

    return run


def collect(runner: Runner, role_prefix: str = "") -> Tuple[Dict[str, List[Any]], List[str]]:
    """Return (snapshot, errors). A denied call is recorded, never silently treated as empty."""
    errors: List[str] = []

    def call(args: List[str]) -> Dict[str, Any]:
        try:
            return runner(args)
        except (RuntimeError, subprocess.TimeoutExpired) as exc:
            errors.append(f"{' '.join(args[:2])}: {str(exc).splitlines()[0][:200] if str(exc) else 'failed'}")
            return {}

    snapshot: Dict[str, List[Any]] = {}
    for key, args in COMMANDS.items():
        response = call(args)
        if key == "instances":
            snapshot[key] = [i for r in response.get("Reservations", []) for i in r.get("Instances", [])]
        else:
            snapshot[key] = response.get(RESPONSE_KEYS[key], [])
    if role_prefix:
        snapshot["roles"] = [r for r in snapshot["roles"] if r.get("RoleName", "").startswith(role_prefix)]

    snapshot.update(clusters=[], nodegroups=[], addons=[], elb_tags=[], role_policies=[], access_entries=[],
                    inline_policies=[], policy_documents=[])
    for name in call(["eks", "list-clusters"]).get("clusters", []):
        cluster = call(["eks", "describe-cluster", "--name", name]).get("cluster")
        if cluster:
            snapshot["clusters"].append(cluster)
        for ng in call(["eks", "list-nodegroups", "--cluster-name", name]).get("nodegroups", []):
            detail = call(["eks", "describe-nodegroup", "--cluster-name", name, "--nodegroup-name", ng])
            if detail.get("nodegroup"):
                snapshot["nodegroups"].append(detail["nodegroup"])
        for addon in call(["eks", "list-addons", "--cluster-name", name]).get("addons", []):
            snapshot["addons"].append({"clusterName": name, "addonName": addon})
        for principal in call(["eks", "list-access-entries", "--cluster-name", name]).get("accessEntries", []):
            policies = call(["eks", "list-associated-access-policies", "--cluster-name", name,
                             "--principal-arn", principal]).get("associatedAccessPolicies", [])
            snapshot["access_entries"].append({"clusterName": name, "principalArn": principal,
                                               "policies": [p.get("policyArn") for p in policies]})

    arns = [lb["LoadBalancerArn"] for lb in snapshot["load_balancers"]]
    arns += [tg["TargetGroupArn"] for tg in snapshot["target_groups"]]
    for start in range(0, len(arns), 20):  # describe-tags accepts 20 ARNs per call
        response = call(["elbv2", "describe-tags", "--resource-arns", *arns[start:start + 20]])
        snapshot["elb_tags"].extend(response.get("TagDescriptions", []))

    for role in snapshot["roles"]:
        if role.get("Path", "/").startswith("/aws-service-role/"):
            continue
        response = call(["iam", "list-attached-role-policies", "--role-name", role["RoleName"]])
        snapshot["role_policies"].append({
            "RoleArn": role["Arn"],
            "AttachedPolicies": response.get("AttachedPolicies", []),
        })
        for name in call(["iam", "list-role-policies", "--role-name", role["RoleName"]]).get("PolicyNames", []):
            document = call(["iam", "get-role-policy", "--role-name", role["RoleName"], "--policy-name", name])
            snapshot["inline_policies"].append(
                {"RoleArn": role["Arn"], "PolicyName": name, "Document": document.get("PolicyDocument", {})})
    # customer managed policies only: AWS managed ones grant on wildcards, which say nothing here
    attached = {p["PolicyArn"] for r in snapshot["role_policies"] for p in r["AttachedPolicies"]}
    for arn in sorted(a for a in attached if ":iam::aws:" not in a):
        version = call(["iam", "get-policy", "--policy-arn", arn]).get("Policy", {}).get("DefaultVersionId")
        if version:
            document = call(["iam", "get-policy-version", "--policy-arn", arn, "--version-id", version])
            snapshot["policy_documents"].append(
                {"PolicyArn": arn, "Document": document.get("PolicyVersion", {}).get("Document", {})})
    return snapshot, errors


def verify_credentials(runner: Runner) -> str:
    """Return the account ID. get-caller-identity cannot be denied by IAM or SCPs."""
    return runner(["sts", "get-caller-identity"]).get("Account", "")


def redact(obj: Any) -> Any:
    if isinstance(obj, dict):
        key = str(obj.get("Key", "")).lower().replace("_", "").replace("-", "")
        if "Value" in obj and any(tok in key for tok in SENSITIVE_TAG_TOKENS):
            return {"Key": obj.get("Key")}
        return {k: redact(v) for k, v in obj.items() if k.lower() not in DROP_KEYS}
    if isinstance(obj, list):
        return [redact(item) for item in obj]
    return obj


def _tags(item: Dict[str, Any]) -> Dict[str, str]:
    return {t.get("Key", ""): t.get("Value", "") for t in item.get("Tags", [])}


def _tail(arn: str) -> str:
    return arn.rsplit("/", 1)[-1]


def _irsa_subjects(trust: Any) -> List[str]:
    """Extract `ns/name` service accounts named by an OIDC trust policy."""
    found: List[str] = []
    statements = trust.get("Statement", []) if isinstance(trust, dict) else []
    for statement in statements:
        for operator in (statement.get("Condition") or {}).values():
            for key, value in operator.items():
                if not key.endswith(":sub"):
                    continue
                for subject in value if isinstance(value, list) else [value]:
                    parts = str(subject).split(":")
                    if len(parts) == 4 and parts[:2] == ["system", "serviceaccount"] and "*" not in subject:
                        found.append(f"{parts[2]}/{parts[3]}")
    return found


class _Graph:
    def __init__(self, account_id: str, region: str) -> None:
        self.account_id = account_id
        self.region = region
        self.nodes: Dict[str, Dict[str, Any]] = {}
        self.edges: Dict[Tuple[str, str, str], Dict[str, Any]] = {}

    def node(self, kind: str, ident: str, label: str = "", **props: Any) -> str:
        node_id = f"aws:{kind}/{ident}" if ident else f"aws:{kind}"
        if node_id not in self.nodes:
            self.nodes[node_id] = {
                "id": node_id,
                "label": label or ident or kind,
                "type": "aws_resource",
                "source_file": f"aws://{self.account_id}/{self.region}/{kind}/{ident}",
                "properties": {"assetType": kind, "status": "Active"},
            }
        self.nodes[node_id]["properties"].update({k: v for k, v in props.items() if v not in (None, "", [])})
        return node_id

    def edge(self, source: str, relation: str, target: str) -> None:
        if source and target and source != target:
            self.edges.setdefault(
                (source, relation, target),
                {"source": source, "relation": relation, "target": target, "confidence": "EXTRACTED"},
            )


def build_graphify(
    snapshot: Dict[str, List[Any]],
    account_id: str = "",
    region: str = "",
    errors: Optional[List[str]] = None,
) -> Dict[str, Any]:
    data = redact(snapshot)
    g = _Graph(account_id, region)
    get = lambda key: data.get(key, [])  # noqa: E731

    def vpc(ident: str) -> str:
        return g.node("vpc", ident) if ident else ""

    def subnet(ident: str) -> str:
        return g.node("subnet", ident)

    def sg(ident: str) -> str:
        return g.node("security-group", ident)

    def role(arn: str) -> str:
        return g.node("iam-role", _tail(arn), arn=arn) if arn else ""

    def kms(arn: str) -> str:
        return g.node("kms-key", _tail(arn), arn=arn) if arn else ""

    for item in get("vpcs"):
        g.node("vpc", item["VpcId"], _tags(item).get("Name", ""), cidr=item.get("CidrBlock"))
    for item in get("subnets"):
        nid = g.node("subnet", item["SubnetId"], _tags(item).get("Name", ""),
                     az=item.get("AvailabilityZone"), cidr=item.get("CidrBlock"))
        g.edge(vpc(item.get("VpcId", "")), "contains", nid)
    for item in get("internet_gateways"):
        nid = g.node("internet-gateway", item["InternetGatewayId"])
        for attachment in item.get("Attachments", []):
            g.edge(vpc(attachment.get("VpcId", "")), "contains", nid)
    for item in get("nat_gateways"):
        if item.get("State") == "deleted":
            continue
        nid = g.node("nat-gateway", item["NatGatewayId"], state=item.get("State"))
        g.edge(vpc(item.get("VpcId", "")), "contains", nid)
        if item.get("SubnetId"):
            g.edge(nid, "uses-subnet", subnet(item["SubnetId"]))
    for table in get("route_tables"):
        targets = []
        for route in table.get("Routes", []):
            if route.get("NatGatewayId"):
                targets.append(g.node("nat-gateway", route["NatGatewayId"]))
            elif str(route.get("GatewayId", "")).startswith("igw-"):
                targets.append(g.node("internet-gateway", route["GatewayId"]))
        for assoc in table.get("Associations", []):
            if assoc.get("SubnetId"):
                for target in targets:
                    g.edge(subnet(assoc["SubnetId"]), "routes-via", target)

    for item in get("security_groups"):
        nid = g.node("security-group", item["GroupId"], item.get("GroupName", ""))
        g.edge(vpc(item.get("VpcId", "")), "contains", nid)
        for rule in item.get("IpPermissions", []):
            for pair in rule.get("UserIdGroupPairs", []):
                g.edge(sg(pair["GroupId"]), "allows-ingress-to", nid)
            if any(r.get("CidrIp") == "0.0.0.0/0" for r in rule.get("IpRanges", [])):
                g.edge(g.node("internet", "", "0.0.0.0/0"), "allows-ingress-to", nid)

    for item in get("clusters"):
        name = item["name"]
        nid = g.node("eks-cluster", name, arn=item.get("arn"), version=item.get("version"))
        cfg = item.get("resourcesVpcConfig", {})
        for sid in cfg.get("subnetIds", []):
            g.edge(nid, "uses-subnet", subnet(sid))
        for gid in [cfg.get("clusterSecurityGroupId"), *cfg.get("securityGroupIds", [])]:
            if gid:
                g.edge(nid, "uses-security-group", sg(gid))
        g.edge(nid, "uses-role", role(item.get("roleArn", "")))
        for enc in item.get("encryptionConfig", []):
            g.edge(nid, "encrypted-by-kms", kms(enc.get("provider", {}).get("keyArn", "")))
    nodegroup_ids: Dict[str, str] = {}
    for item in get("nodegroups"):
        cluster, name = item["clusterName"], item["nodegroupName"]
        nid = g.node("eks-nodegroup", f"{cluster}/{name}", name,
                     instanceTypes=item.get("instanceTypes"), capacityType=item.get("capacityType"))
        nodegroup_ids[name] = nid
        g.edge(g.node("eks-cluster", cluster), "contains", nid)
        g.edge(nid, "uses-role", role(item.get("nodeRole", "")))
        for sid in item.get("subnets", []):
            g.edge(nid, "uses-subnet", subnet(sid))
    for item in get("addons"):
        nid = g.node("eks-addon", f"{item['clusterName']}/{item['addonName']}", item["addonName"])
        g.edge(g.node("eks-cluster", item["clusterName"]), "contains", nid)

    for item in get("instances"):
        if item.get("State", {}).get("Name") == "terminated":
            continue
        tags = _tags(item)
        nid = g.node("instance", item["InstanceId"], tags.get("Name", ""),
                     instanceType=item.get("InstanceType"),
                     privateDnsName=item.get("PrivateDnsName"))
        if item.get("SubnetId"):
            g.edge(nid, "uses-subnet", subnet(item["SubnetId"]))
        for group in item.get("SecurityGroups", []):
            g.edge(nid, "uses-security-group", sg(group["GroupId"]))
        parent = nodegroup_ids.get(tags.get("eks:nodegroup-name", ""))
        if parent:
            g.edge(parent, "contains", nid)
    for item in get("volumes"):
        nid = g.node("volume", item["VolumeId"], encrypted=item.get("Encrypted"), size=item.get("Size"))
        for attachment in item.get("Attachments", []):
            g.edge(g.node("instance", attachment["InstanceId"]), "contains", nid)
        g.edge(nid, "encrypted-by-kms", kms(item.get("KmsKeyId", "")))

    for item in get("addresses"):
        g.node("elastic-ip", item["AllocationId"], publicIp=item.get("PublicIp"))
    for item in get("nat_gateways"):
        if item.get("State") != "deleted":
            for address in item.get("NatGatewayAddresses", []):
                if address.get("AllocationId"):
                    g.edge(g.node("nat-gateway", item["NatGatewayId"]), "uses-address",
                           g.node("elastic-ip", address["AllocationId"]))

    providers = {p["Arn"].split(":oidc-provider/", 1)[-1]: p["Arn"] for p in get("oidc_providers")}
    for item in get("clusters"):
        issuer = item.get("identity", {}).get("oidc", {}).get("issuer", "").replace("https://", "")
        if issuer in providers:
            g.edge(g.node("eks-cluster", item["name"]), "issues-tokens-for",
                   g.node("oidc-provider", issuer, arn=providers[issuer]))
    for item in get("access_entries"):
        nid = role(item["principalArn"])
        g.nodes[nid]["properties"]["accessPolicies"] = [_tail(p) for p in item.get("policies", []) if p]
        g.edge(nid, "has-cluster-access", g.node("eks-cluster", item["clusterName"]))

    lb_by_arn: Dict[str, str] = {}
    for item in get("load_balancers"):
        nid = g.node("load-balancer", item["LoadBalancerName"], arn=item["LoadBalancerArn"],
                     scheme=item.get("Scheme"), dnsName=item.get("DNSName"))
        lb_by_arn[item["LoadBalancerArn"]] = nid
        g.edge(vpc(item.get("VpcId", "")), "contains", nid)
        for gid in item.get("SecurityGroups", []):
            g.edge(nid, "uses-security-group", sg(gid))
        for zone in item.get("AvailabilityZones", []):
            if zone.get("SubnetId"):
                g.edge(nid, "uses-subnet", subnet(zone["SubnetId"]))
    tg_by_arn: Dict[str, str] = {}
    for item in get("target_groups"):
        nid = g.node("target-group", item["TargetGroupName"], targetType=item.get("TargetType"))
        tg_by_arn[item.get("TargetGroupArn", "")] = nid
        for arn in item.get("LoadBalancerArns", []):
            if arn in lb_by_arn:
                g.edge(lb_by_arn[arn], "targets", nid)
    for item in get("elb_tags"):
        nid = lb_by_arn.get(item.get("ResourceArn", ""))
        stack = _tags(item).get("service.k8s.aws/stack")
        if nid and stack:
            g.nodes[nid]["properties"]["k8sService"] = stack
        tg = tg_by_arn.get(item.get("ResourceArn", ""))
        resource = _tags(item).get("service.k8s.aws/resource", "")
        if tg and "/" in resource:
            g.nodes[tg]["properties"]["k8sService"] = resource.split(":")[0]

    for item in get("roles"):
        nid = role(item["Arn"])
        subjects = _irsa_subjects(item.get("AssumeRolePolicyDocument"))
        if subjects:
            g.nodes[nid]["properties"]["irsaSubjects"] = subjects
    for item in get("role_policies"):
        for policy in item.get("AttachedPolicies", []):
            g.edge(role(item["RoleArn"]), "has-policy",
                   g.node("iam-policy", policy["PolicyName"], arn=policy.get("PolicyArn")))

    for item in get("ecr_repositories"):
        nid = g.node("ecr-repository", item["repositoryName"], arn=item.get("repositoryArn"),
                     repositoryUri=item.get("repositoryUri"))
        g.edge(nid, "encrypted-by-kms", kms(item.get("encryptionConfiguration", {}).get("kmsKey", "")))
    for item in get("secrets"):
        nid = g.node("secret", item["Name"], arn=item.get("ARN"))
        g.edge(nid, "encrypted-by-kms", kms(item.get("KmsKeyId", "")))
    for item in get("log_groups"):
        nid = g.node("log-group", item["logGroupName"], retentionInDays=item.get("retentionInDays", "never expires"),
                     arn=str(item.get("arn", "")).removesuffix(":*"))
        parts = item["logGroupName"].split("/")
        if (
            item["logGroupName"].startswith("/aws/eks/")
            and len(parts) == 5
            and parts[4] == "cluster"
            and f"aws:eks-cluster/{parts[3]}" in g.nodes
        ):
            g.edge(f"aws:eks-cluster/{parts[3]}", "logs-to", nid)

    filters: Dict[Tuple[str, str], str] = {}
    for item in get("metric_filters"):
        nid = g.node("metric-filter", item["filterName"])
        g.edge(nid, "reads-from", g.node("log-group", item["logGroupName"]))
        for transform in item.get("metricTransformations", []):
            filters[(transform.get("metricNamespace", ""), transform.get("metricName", ""))] = nid
    for item in get("topics"):
        g.node("sns-topic", item["TopicArn"].rsplit(":", 1)[-1], arn=item["TopicArn"])
    for item in get("subscriptions"):
        # protocol only: the endpoint is a person's address or a webhook URL
        topic = g.nodes.get(f"aws:sns-topic/{item.get('TopicArn', '').rsplit(':', 1)[-1]}")
        if topic:
            topic["properties"].setdefault("subscriberProtocols", []).append(item.get("Protocol"))
    for item in get("alarms"):
        nid = g.node("alarm", item["AlarmName"])
        source = filters.get((item.get("Namespace", ""), item.get("MetricName", "")))
        if source:
            g.edge(nid, "watches", source)
        for action in item.get("AlarmActions", []):
            if ":sns:" in action:
                g.edge(nid, "notifies", g.node("sns-topic", action.rsplit(":", 1)[-1], arn=action))
    for item in get("dashboards"):
        g.node("dashboard", item["DashboardName"])
    for item in get("flow_logs"):
        nid = g.node("flow-log", item["FlowLogId"], trafficType=item.get("TrafficType"))
        if str(item.get("ResourceId", "")).startswith("vpc-"):
            g.edge(nid, "records", vpc(item["ResourceId"]))
        if item.get("LogGroupName"):
            g.edge(nid, "writes-to", g.node("log-group", item["LogGroupName"]))
        g.edge(nid, "uses-role", role(item.get("DeliverLogsPermissionArn", "")))

    for item in get("kms_aliases"):
        node = g.nodes.get(f"aws:kms-key/{item.get('TargetKeyId')}")
        if node:
            node["label"] = item["AliasName"]

    # IAM policy -> resources it allows. Runs last so every target node already exists.
    # A key may be referenced nowhere else (OpenBao's unseal key), so concrete key ARNs get a node.
    for item in [*get("policy_documents"), *get("inline_policies")]:
        statements = (item.get("Document") or {}).get("Statement", [])
        for statement in statements if isinstance(statements, list) else [statements]:
            resources = statement.get("Resource", [])
            for resource in resources if isinstance(resources, list) else [resources]:
                resource = str(resource)
                if (
                    statement.get("Effect") == "Allow"
                    and ":kms:" in resource
                    and ":key/" in resource
                    and "*" not in resource
                ):
                    kms(resource)
    for item in get("kms_aliases"):
        node = g.nodes.get(f"aws:kms-key/{item.get('TargetKeyId')}")
        if node:
            node["label"] = item["AliasName"]
    addressable = [(n["properties"]["arn"], node_id) for node_id, n in g.nodes.items()
                   if node_id.startswith(("aws:kms-key/", "aws:secret/", "aws:log-group/", "aws:ecr-repository/"))
                   and n["properties"].get("arn")]

    def grant(source: str, document: Any) -> None:
        statements = document.get("Statement", []) if isinstance(document, dict) else []
        for statement in statements if isinstance(statements, list) else [statements]:
            if statement.get("Effect") != "Allow":
                continue
            resources = statement.get("Resource", [])
            for pattern in resources if isinstance(resources, list) else [resources]:
                pattern = str(pattern).removesuffix(":*")
                if pattern == "*":
                    continue
                pattern = pattern.replace("[", "[[]")  # IAM knows only * and ?
                for arn, target in addressable:
                    if fnmatch.fnmatchcase(arn, pattern):
                        g.edge(source, "grants-access-to", target)

    policy_ids = {n["properties"].get("arn"): node_id for node_id, n in g.nodes.items()
                  if node_id.startswith("aws:iam-policy/")}
    for item in get("policy_documents"):
        if item["PolicyArn"] in policy_ids:
            grant(policy_ids[item["PolicyArn"]], item.get("Document"))
    for item in get("inline_policies"):
        grant(role(item["RoleArn"]), item.get("Document"))

    return {
        "directed": True,
        "multigraph": False,
        "graph": {
            "source": "aws_catalog",
            "account_id": account_id,
            "region": region,
            "evidence_boundary": "live aws describe/list, one region plus IAM, listed services only",
            "incomplete": list(errors or []),
        },
        "nodes": list(g.nodes.values()),
        "links": list(g.edges.values()),
    }


def merge_with_graphify(aws_graph: Dict[str, Any], base_path: Path) -> Dict[str, Any]:
    """Merge into a Graphify JSON and bridge AWS nodes to Kubernetes nodes."""
    base = json.loads(base_path.read_text(encoding="utf-8"))
    nodes = {n["id"]: n for n in base.get("nodes", [])}
    for node in aws_graph.get("nodes", []):
        nodes.setdefault(node["id"], node)

    links = list(base.get("links", []))
    seen = {(e["source"], e["relation"], e["target"]) for e in links}

    def add(source: str, relation: str, target: str, confidence: str = "EXTRACTED") -> None:
        if source in nodes and target in nodes and (source, relation, target) not in seen:
            seen.add((source, relation, target))
            links.append({"source": source, "relation": relation, "target": target, "confidence": confidence})

    for e in aws_graph.get("links", []):
        add(e["source"], e["relation"], e["target"], e.get("confidence", "EXTRACTED"))
    secrets = {n["label"]: n["id"] for n in aws_graph.get("nodes", []) if n["id"].startswith("aws:secret/")}
    repositories = {n["properties"]["repositoryUri"]: n["id"] for n in aws_graph.get("nodes", [])
                    if n.get("properties", {}).get("repositoryUri")}
    for node in base.get("nodes", []):
        props = node.get("properties") or {}
        for key in props.get("remoteKeys", []):
            add(node["id"], "reads-remote-secret", secrets.get(key, ""))
        for image in props.get("images", []):
            # exact registry/repository match, so another account's registry never links
            repository = image.split("@")[0]
            if ":" in repository.rsplit("/", 1)[-1]:
                repository = repository.rsplit(":", 1)[0]
            add(node["id"], "pulls-image-from", repositories.get(repository, ""))
    for node in aws_graph.get("nodes", []):
        props = node.get("properties", {})
        for subject in props.get("irsaSubjects", []):
            add(f"k8s:core/ServiceAccount/{subject}", "irsa-bound", node["id"], "INFERRED")
        if props.get("k8sService"):
            add(node["id"], "routes-to-k8s-service", f"k8s:core/Service/{props['k8sService']}")
        dns = props.get("privateDnsName")
        if dns:
            add(f"k8s:core/Node/_cluster_/{dns}", "runs-on-instance", node["id"], "INFERRED")

    return {
        "directed": True,
        "multigraph": False,
        "graph": {**base.get("graph", {}), "aws": aws_graph.get("graph", {})},
        "nodes": list(nodes.values()),
        "links": links,
    }


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Read-only AWS inventory to Graphify JSON")
    parser.add_argument("--region", required=True)
    parser.add_argument("--profile", default=None, help="AWS CLI profile (default: AWS_PROFILE)")
    parser.add_argument("--role-prefix", default="", help="Only include IAM roles with this name prefix")
    parser.add_argument("--input", type=Path, default=None, help="Offline snapshot JSON instead of live calls")
    parser.add_argument("--merge-with", type=Path, default=None, help="Merge into an existing Graphify JSON")
    parser.add_argument("--out", type=Path, default=None, help="Output file (0600 atomic write)")
    args = parser.parse_args(argv)

    errors: List[str] = []
    account_id = ""
    if args.input:
        snapshot = json.loads(args.input.read_text(encoding="utf-8"))
    else:
        runner = make_runner(args.region, args.profile)
        # Fail once up front instead of once per service
        try:
            account_id = verify_credentials(runner)
        except RuntimeError as exc:
            logger.error("AWS credentials unusable: %s", exc)
            return 2
        snapshot, errors = collect(runner, args.role_prefix)

    graph = build_graphify(snapshot, account_id=account_id, region=args.region, errors=errors)
    if args.merge_with:
        graph = merge_with_graphify(graph, args.merge_with)
    graph = clean_tree(graph)

    if args.out:
        write_graph_atomic(args.out, graph)
        logger.info("Wrote %d nodes and %d links to %s", len(graph["nodes"]), len(graph["links"]), args.out)
    else:
        print(json.dumps(graph, indent=2))
    for error in errors:
        logger.warning("INCOMPLETE %s", error)
    return 1 if errors else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (AttributeError, KeyError, TypeError, ValueError) as exc:
        logger.error("unexpected input shape: %s: %s", type(exc).__name__, exc)
        sys.exit(2)
    except (RuntimeError, OSError, SecretLeakError) as exc:
        logger.error("%s", exc)
        sys.exit(2)
