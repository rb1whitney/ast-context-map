#!/usr/bin/env python3
"""Unit tests for scripts/aws_catalog.py (offline fixtures, no AWS API)."""

import json
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))

import aws_catalog as ac  # noqa: E402

CLUSTER_ARN = "arn:aws:eks:us-east-1:111122223333:cluster/mesh-dev"
ROLE_ARN = "arn:aws:iam::111122223333:role/mesh-dev-external-secrets-irsa"
NODE_ROLE_ARN = "arn:aws:iam::111122223333:role/mesh-dev-node-role"
KEY_ARN = "arn:aws:kms:us-east-1:111122223333:key/abc"
LB_ARN = "arn:aws:elasticloadbalancing:us-east-1:111122223333:loadbalancer/net/k8s-istio/1"
TG_ARN = "arn:aws:elasticloadbalancing:us-east-1:111122223333:targetgroup/k8s-istio/2"

SNAPSHOT = {
    "vpcs": [{"VpcId": "vpc-1", "CidrBlock": "10.10.0.0/16", "Tags": [{"Key": "Name", "Value": "mesh-dev-vpc"}]}],
    "subnets": [
        {"SubnetId": "subnet-pub", "VpcId": "vpc-1", "AvailabilityZone": "us-east-1a"},
        {"SubnetId": "subnet-priv", "VpcId": "vpc-1", "AvailabilityZone": "us-east-1a"},
    ],
    "nat_gateways": [{"NatGatewayId": "nat-1", "VpcId": "vpc-1", "SubnetId": "subnet-pub", "State": "available"}],
    "internet_gateways": [{"InternetGatewayId": "igw-1", "Attachments": [{"VpcId": "vpc-1"}]}],
    "route_tables": [
        {"RouteTableId": "rtb-1", "VpcId": "vpc-1", "Associations": [{"SubnetId": "subnet-priv"}],
         "Routes": [{"DestinationCidrBlock": "0.0.0.0/0", "NatGatewayId": "nat-1"}]},
    ],
    "security_groups": [
        {"GroupId": "sg-cluster", "VpcId": "vpc-1", "GroupName": "eks-cluster-sg", "IpPermissions": [
            {"UserIdGroupPairs": [{"GroupId": "sg-lb"}], "IpRanges": []}]},
        {"GroupId": "sg-lb", "VpcId": "vpc-1", "GroupName": "k8s-lb", "IpPermissions": [
            {"IpRanges": [{"CidrIp": "0.0.0.0/0"}], "UserIdGroupPairs": []}]},
    ],
    "instances": [{
        "InstanceId": "i-1", "VpcId": "vpc-1", "SubnetId": "subnet-priv", "InstanceType": "m7i-flex.large",
        "SecurityGroups": [{"GroupId": "sg-cluster"}], "UserData": "DO_NOT_KEEP",
        "Tags": [
            {"Key": "eks:nodegroup-name", "Value": "mesh-dev-nodes"},
            {"Key": "api_token", "Value": "DO_NOT_KEEP"},
        ],
    }],
    "volumes": [{"VolumeId": "vol-1", "Encrypted": True, "Attachments": [{"InstanceId": "i-1"}]}],
    "clusters": [{
        "name": "mesh-dev", "arn": CLUSTER_ARN, "version": "1.36", "roleArn": NODE_ROLE_ARN,
        "certificateAuthority": {"data": "DO_NOT_KEEP"},
        "resourcesVpcConfig": {"subnetIds": ["subnet-priv"], "clusterSecurityGroupId": "sg-cluster", "vpcId": "vpc-1"},
        "encryptionConfig": [{"provider": {"keyArn": KEY_ARN}}],
    }],
    "nodegroups": [{"clusterName": "mesh-dev", "nodegroupName": "mesh-dev-nodes", "nodeRole": NODE_ROLE_ARN,
                    "subnets": ["subnet-priv"]}],
    "addons": [{"clusterName": "mesh-dev", "addonName": "vpc-cni", "configurationValues": "DO_NOT_KEEP"}],
    "load_balancers": [{"LoadBalancerArn": LB_ARN, "LoadBalancerName": "k8s-istio", "VpcId": "vpc-1",
                        "Scheme": "internet-facing", "SecurityGroups": ["sg-lb"],
                        "AvailabilityZones": [{"SubnetId": "subnet-pub"}]}],
    "target_groups": [{"TargetGroupArn": TG_ARN, "TargetGroupName": "k8s-istio", "VpcId": "vpc-1",
                       "LoadBalancerArns": [LB_ARN]}],
    "elb_tags": [{"ResourceArn": LB_ARN, "Tags": [
        {"Key": "service.k8s.aws/stack", "Value": "istio-system/istio-gateway"}]}],
    "roles": [
        {"RoleName": "mesh-dev-external-secrets-irsa", "Arn": ROLE_ARN, "AssumeRolePolicyDocument": {"Statement": [{
            "Condition": {"StringEquals": {
                "oidc.eks.us-east-1.amazonaws.com/id/X:sub": (
                    "system:serviceaccount:external-secrets:external-secrets"
                )}}}]}},
        {"RoleName": "mesh-dev-node-role", "Arn": NODE_ROLE_ARN, "AssumeRolePolicyDocument": {"Statement": []}},
    ],
    "role_policies": [{"RoleArn": ROLE_ARN, "AttachedPolicies": [{
        "PolicyName": "mesh-dev-secrets-read",
        "PolicyArn": "arn:aws:iam::111122223333:policy/mesh-dev-secrets-read",
    }]}],
    "ecr_repositories": [{"repositoryName": "mesh-dev/edge-gateway",
                          "repositoryArn": "arn:aws:ecr:us-east-1:111122223333:repository/mesh-dev/edge-gateway",
                          "repositoryUri": "111122223333.dkr.ecr.us-east-1.amazonaws.com/mesh-dev/edge-gateway",
                          "encryptionConfiguration": {"kmsKey": KEY_ARN}}],
    "secrets": [{"Name": "mesh/dev/edge-gateway", "KmsKeyId": KEY_ARN,
                 "ARN": "arn:aws:secretsmanager:us-east-1:111122223333:secret:mesh/dev/edge-gateway-a1"}],
    "log_groups": [{"logGroupName": "/aws/eks/mesh-dev/cluster", "retentionInDays": 7}],
}


def rels(graph):
    return {(e["source"], e["relation"], e["target"]) for e in graph["links"]}


class TestAwsCatalog(unittest.TestCase):
    def test_only_read_only_calls_and_never_secret_values(self):
        self.assertTrue(ac.COMMANDS)
        for args in ac.COMMANDS.values():
            self.assertTrue(ac.is_read_only(args), args)
        for bad in (["secretsmanager", "get-secret-value"], ["ssm", "get-parameter"],
                    ["ec2", "delete-vpc"], ["ec2", "describe-instance-attribute"]):
            self.assertFalse(ac.is_read_only(bad), bad)

    def test_preflight_uses_a_call_that_policies_allow(self):
        calls = []

        def runner(args):
            calls.append(args)
            return {"Account": "111122223333"}

        self.assertEqual(ac.verify_credentials(runner), "111122223333")
        self.assertEqual(calls, [["sts", "get-caller-identity"]])
        self.assertTrue(ac.is_read_only(["sts", "get-caller-identity"]))
        self.assertFalse(ac.is_read_only(["sts", "get-session-token"]))

    def test_redacts_sensitive_fields(self):
        serialized = json.dumps(ac.build_graphify(SNAPSHOT, account_id="111122223333", region="us-east-1"))
        self.assertNotIn("DO_NOT_KEEP", serialized)

    def test_network_compute_and_identity_edges(self):
        edges = rels(ac.build_graphify(SNAPSHOT, account_id="111122223333", region="us-east-1"))
        expected = [
            ("aws:vpc/vpc-1", "contains", "aws:subnet/subnet-priv"),
            ("aws:subnet/subnet-priv", "routes-via", "aws:nat-gateway/nat-1"),
            ("aws:nat-gateway/nat-1", "uses-subnet", "aws:subnet/subnet-pub"),
            ("aws:security-group/sg-lb", "allows-ingress-to", "aws:security-group/sg-cluster"),
            ("aws:internet", "allows-ingress-to", "aws:security-group/sg-lb"),
            ("aws:eks-cluster/mesh-dev", "uses-subnet", "aws:subnet/subnet-priv"),
            ("aws:eks-cluster/mesh-dev", "encrypted-by-kms", "aws:kms-key/abc"),
            ("aws:eks-cluster/mesh-dev", "contains", "aws:eks-nodegroup/mesh-dev/mesh-dev-nodes"),
            ("aws:eks-cluster/mesh-dev", "contains", "aws:eks-addon/mesh-dev/vpc-cni"),
            ("aws:eks-nodegroup/mesh-dev/mesh-dev-nodes", "contains", "aws:instance/i-1"),
            ("aws:instance/i-1", "contains", "aws:volume/vol-1"),
            ("aws:load-balancer/k8s-istio", "uses-security-group", "aws:security-group/sg-lb"),
            ("aws:load-balancer/k8s-istio", "targets", "aws:target-group/k8s-istio"),
            ("aws:iam-role/mesh-dev-external-secrets-irsa", "has-policy", "aws:iam-policy/mesh-dev-secrets-read"),
            ("aws:secret/mesh/dev/edge-gateway", "encrypted-by-kms", "aws:kms-key/abc"),
        ]
        for edge in expected:
            self.assertIn(edge, edges)

    def test_every_edge_endpoint_is_a_node(self):
        graph = ac.build_graphify(SNAPSHOT, account_id="111122223333", region="us-east-1")
        ids = {n["id"] for n in graph["nodes"]}
        for e in graph["links"]:
            self.assertIn(e["source"], ids)
            self.assertIn(e["target"], ids)

    def test_merge_bridges_irsa_and_nlb_to_kubernetes(self):
        sa = "k8s:core/ServiceAccount/external-secrets/external-secrets"
        svc = "k8s:core/Service/istio-system/istio-gateway"
        base = {"nodes": [{"id": sa, "type": "k8s_resource"}, {"id": svc, "type": "k8s_resource"}], "links": []}
        graph = ac.build_graphify(SNAPSHOT, account_id="111122223333", region="us-east-1")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "base.json"
            path.write_text(json.dumps(base), encoding="utf-8")
            edges = rels(ac.merge_with_graphify(graph, path))
        self.assertIn((sa, "irsa-bound", "aws:iam-role/mesh-dev-external-secrets-irsa"), edges)
        self.assertIn(("aws:load-balancer/k8s-istio", "routes-to-k8s-service", svc), edges)

    def test_collect_uses_runner_and_records_denied_calls(self):
        def runner(args):
            if args[:2] == ["eks", "list-clusters"]:
                return {"clusters": ["mesh-dev"]}
            if args[:2] == ["eks", "describe-cluster"]:
                return {"cluster": SNAPSHOT["clusters"][0]}
            if args[:2] == ["ec2", "describe-vpcs"]:
                return {"Vpcs": SNAPSHOT["vpcs"]}
            if args[0] == "ecr":
                raise RuntimeError("AccessDenied")
            return {}

        snapshot, errors = ac.collect(runner)
        self.assertEqual(snapshot["vpcs"], SNAPSHOT["vpcs"])
        self.assertEqual(snapshot["clusters"][0]["name"], "mesh-dev")
        self.assertTrue(any("ecr" in e for e in errors), errors)
        graph = ac.build_graphify(snapshot, account_id="1", region="us-east-1", errors=errors)
        self.assertEqual(graph["graph"]["incomplete"], errors)

    def test_query_footer_reports_live_cloud_boundary(self):
        import subprocess

        graph = ac.build_graphify(SNAPSHOT, account_id="1", region="us-east-1")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "g.json"
            path.write_text(json.dumps(graph), encoding="utf-8")
            out = subprocess.run(
                [sys.executable, str(SCRIPTS / "semantic_query.py"), "--graph", str(path), "query", "mesh-dev"],
                capture_output=True, text=True, check=True).stdout
        self.assertIn("Evidence boundary: live cloud inventory", out)

    def test_atomic_write_permissions_0600(self):
        graph = ac.build_graphify(SNAPSHOT, account_id="1", region="us-east-1")
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "aws.json"
            ac.write_graph_atomic(out, graph)
            # drvfs mounts ignore chmod, so assert on a native filesystem path only
            self.assertEqual(stat.S_IMODE(os.stat(out).st_mode), 0o600)
            self.assertEqual(len(json.loads(out.read_text())["nodes"]), len(graph["nodes"]))



class TestCrossLayerBridges(unittest.TestCase):
    """Secret, image, target group, access and identity links found missing on the first live run."""

    ACCOUNT = "111122223333"

    def snapshot(self):
        extra = {
            "target_groups": [{"TargetGroupArn": TG_ARN, "TargetGroupName": "k8s-istio", "LoadBalancerArns": [LB_ARN]}],
            "elb_tags": SNAPSHOT["elb_tags"] + [{"ResourceArn": TG_ARN, "Tags": [
                {"Key": "service.k8s.aws/resource", "Value": "istio-system/istio-gateway:80"}]}],
            "clusters": [{**SNAPSHOT["clusters"][0], "identity": {"oidc": {
                "issuer": "https://oidc.eks.us-east-1.amazonaws.com/id/X"}}}],
            "oidc_providers": [{
                "Arn": "arn:aws:iam::111122223333:oidc-provider/oidc.eks.us-east-1.amazonaws.com/id/X",
            }],
            "access_entries": [{"clusterName": "mesh-dev", "principalArn": NODE_ROLE_ARN,
                                "policies": ["arn:aws:eks::aws:cluster-access-policy/AmazonEKSClusterAdminPolicy"]}],
            "addresses": [{"AllocationId": "eipalloc-1", "PublicIp": "203.0.113.9"}],
            "nat_gateways": [{**SNAPSHOT["nat_gateways"][0], "NatGatewayAddresses": [{"AllocationId": "eipalloc-1"}]}],
            "kms_aliases": [{"AliasName": "alias/mesh-dev-eks-key", "TargetKeyId": "abc"}],
        }
        return {**SNAPSHOT, **extra}

    def graph(self):
        return ac.build_graphify(self.snapshot(), account_id=self.ACCOUNT, region="us-east-1")

    def test_access_oidc_eip_and_kms_alias(self):
        graph = self.graph()
        edges = rels(graph)
        nodes = {n["id"]: n for n in graph["nodes"]}
        self.assertIn(("aws:iam-role/mesh-dev-node-role", "has-cluster-access", "aws:eks-cluster/mesh-dev"), edges)
        provider = "aws:oidc-provider/oidc.eks.us-east-1.amazonaws.com/id/X"
        self.assertIn(("aws:eks-cluster/mesh-dev", "issues-tokens-for", provider), edges)
        self.assertIn(("aws:nat-gateway/nat-1", "uses-address", "aws:elastic-ip/eipalloc-1"), edges)
        self.assertEqual(nodes["aws:kms-key/abc"]["label"], "alias/mesh-dev-eks-key")

    def test_merge_links_secrets_images_and_target_groups(self):
        es = "k8s:external-secrets.io/ExternalSecret/app/edge-secrets"
        deploy = "k8s:apps/Deployment/app/edge-gateway"
        other = "k8s:apps/Deployment/app/foreign-registry"
        svc = "k8s:core/Service/istio-system/istio-gateway"
        registry = "dkr.ecr.us-east-1.amazonaws.com/mesh-dev/edge-gateway:v1"
        base = {"links": [], "nodes": [
            {"id": es, "properties": {"remoteKeys": ["mesh/dev/edge-gateway"]}},
            {"id": deploy, "properties": {"images": [f"{self.ACCOUNT}.{registry}"]}},
            {"id": other, "properties": {"images": [f"999999999999.{registry}"]}},
            {"id": svc},
        ]}
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "base.json"
            path.write_text(json.dumps(base), encoding="utf-8")
            edges = rels(ac.merge_with_graphify(self.graph(), path))
        self.assertIn((es, "reads-remote-secret", "aws:secret/mesh/dev/edge-gateway"), edges)
        self.assertIn((deploy, "pulls-image-from", "aws:ecr-repository/mesh-dev/edge-gateway"), edges)
        self.assertNotIn((other, "pulls-image-from", "aws:ecr-repository/mesh-dev/edge-gateway"), edges)
        self.assertIn(("aws:target-group/k8s-istio", "routes-to-k8s-service", svc), edges)

class TestPolicyAndTelemetry(unittest.TestCase):
    """KMS use through IAM policies and CloudWatch wiring: both showed as 'no dependents' on the live cluster."""

    def snapshot(self):
        policy = "arn:aws:iam::111122223333:policy/mesh-dev-unseal"
        group = "arn:aws:logs:us-east-1:111122223333:log-group:/aws/eks/mesh-dev/cluster:*"
        return {
            **SNAPSHOT,
            "kms_aliases": [],
            "log_groups": [{"logGroupName": "/aws/eks/mesh-dev/cluster", "arn": group}],
            "role_policies": [{"RoleArn": ROLE_ARN, "AttachedPolicies": [
                {"PolicyName": "mesh-dev-unseal", "PolicyArn": policy},
            ]}],
            "policy_documents": [{"PolicyArn": policy, "Document": {"Statement": [
                {"Effect": "Allow", "Action": ["kms:Decrypt"], "Resource": KEY_ARN},
                {"Effect": "Allow", "Action": "secretsmanager:GetSecretValue",
                 "Resource": "arn:aws:secretsmanager:*:*:secret:mesh/dev/*"},
                {"Effect": "Allow", "Action": "logs:PutLogEvents", "Resource": [group]},
                {"Effect": "Allow", "Action": "ec2:Describe*", "Resource": "*"},
                {"Effect": "Deny", "Action": "kms:*", "Resource": "arn:aws:kms:us-east-1:111122223333:key/denied"},
            ]}}],
            "inline_policies": [{"RoleArn": NODE_ROLE_ARN, "PolicyName": "cluster-kms", "Document": {"Statement": {
                "Effect": "Allow", "Action": "kms:Encrypt", "Resource": KEY_ARN}}}],
            "metric_filters": [{"filterName": "mesh-5xx", "logGroupName": "/aws/eks/mesh-dev/cluster",
                                "metricTransformations": [{"metricNamespace": "mesh/dev", "metricName": "errors"}]}],
            "alarms": [{"AlarmName": "mesh-dev-errors", "Namespace": "mesh/dev", "MetricName": "errors",
                        "AlarmActions": ["arn:aws:sns:us-east-1:111122223333:mesh-alerts"]}],
            "topics": [{"TopicArn": "arn:aws:sns:us-east-1:111122223333:mesh-alerts"}],
            "subscriptions": [{"TopicArn": "arn:aws:sns:us-east-1:111122223333:mesh-alerts", "Protocol": "email",
                               "Endpoint": "person@example.com"}],
            "dashboards": [{"DashboardName": "mesh-overview"}],
            "flow_logs": [{"FlowLogId": "fl-1", "ResourceId": "vpc-1", "LogGroupName": "/aws/eks/mesh-dev/cluster",
                           "DeliverLogsPermissionArn": NODE_ROLE_ARN, "TrafficType": "REJECT"}],
        }

    def graph(self):
        return ac.build_graphify(self.snapshot(), account_id="111122223333", region="us-east-1")

    def test_policy_statements_link_to_the_resources_they_allow(self):
        edges = rels(self.graph())
        policy = "aws:iam-policy/mesh-dev-unseal"
        self.assertIn((policy, "grants-access-to", "aws:kms-key/abc"), edges)
        self.assertIn((policy, "grants-access-to", "aws:secret/mesh/dev/edge-gateway"), edges)
        self.assertIn((policy, "grants-access-to", "aws:log-group//aws/eks/mesh-dev/cluster"), edges)
        self.assertIn(("aws:iam-role/mesh-dev-node-role", "grants-access-to", "aws:kms-key/abc"), edges)
        self.assertFalse([e for e in edges if e[2].endswith("/denied")])

    def test_key_named_only_by_a_policy_still_gets_a_node(self):
        only = "arn:aws:kms:us-east-1:111122223333:key/unseal-only"
        snapshot = self.snapshot()
        snapshot["inline_policies"] = [{"RoleArn": NODE_ROLE_ARN, "PolicyName": "unseal", "Document": {"Statement": [
            {"Effect": "Allow", "Action": "kms:Decrypt", "Resource": only},
            {"Effect": "Allow", "Action": "kms:Decrypt", "Resource": "arn:aws:kms:*:*:key/*"}]}}]
        snapshot["kms_aliases"] = [{"AliasName": "alias/mesh-unseal", "TargetKeyId": "unseal-only"}]
        graph = ac.build_graphify(snapshot, account_id="111122223333", region="us-east-1")
        self.assertIn(("aws:iam-role/mesh-dev-node-role", "grants-access-to", "aws:kms-key/unseal-only"), rels(graph))
        nodes = {n["id"]: n for n in graph["nodes"]}
        self.assertEqual(nodes["aws:kms-key/unseal-only"]["label"], "alias/mesh-unseal")
        self.assertNotIn("aws:kms-key/*", nodes)

    def test_only_the_control_plane_group_belongs_to_the_cluster(self):
        snapshot = self.snapshot()
        snapshot["log_groups"].append({"logGroupName": "/aws/eks/mesh-dev/application"})
        edges = rels(ac.build_graphify(snapshot, account_id="1", region="us-east-1"))
        self.assertIn(("aws:eks-cluster/mesh-dev", "logs-to", "aws:log-group//aws/eks/mesh-dev/cluster"), edges)
        self.assertNotIn(("aws:eks-cluster/mesh-dev", "logs-to", "aws:log-group//aws/eks/mesh-dev/application"), edges)

    def test_wildcard_only_resources_create_no_edges(self):
        targets = [
            t for s, r, t in rels(self.graph())
            if r == "grants-access-to" and s == "aws:iam-policy/mesh-dev-unseal"
        ]
        self.assertEqual(len(targets), 3, targets)

    def test_telemetry_chain_and_no_subscriber_address(self):
        graph = self.graph()
        edges = rels(graph)
        for edge in [
            ("aws:metric-filter/mesh-5xx", "reads-from", "aws:log-group//aws/eks/mesh-dev/cluster"),
            ("aws:alarm/mesh-dev-errors", "watches", "aws:metric-filter/mesh-5xx"),
            ("aws:alarm/mesh-dev-errors", "notifies", "aws:sns-topic/mesh-alerts"),
            ("aws:flow-log/fl-1", "records", "aws:vpc/vpc-1"),
            ("aws:flow-log/fl-1", "writes-to", "aws:log-group//aws/eks/mesh-dev/cluster"),
            ("aws:flow-log/fl-1", "uses-role", "aws:iam-role/mesh-dev-node-role"),
        ]:
            self.assertIn(edge, edges)
        self.assertIn("aws:dashboard/mesh-overview", {n["id"] for n in graph["nodes"]})
        self.assertNotIn("person@example.com", json.dumps(graph))

    def test_policy_reads_are_allowed_but_nothing_wider(self):
        for ok in (["iam", "get-policy"], ["iam", "get-policy-version"], ["iam", "get-role-policy"]):
            self.assertTrue(ac.is_read_only(ok), ok)
        for bad in (["iam", "get-user"], ["secretsmanager", "get-secret-value"], ["logs", "get-log-events"]):
            self.assertFalse(ac.is_read_only(bad), bad)


if __name__ == "__main__":
    unittest.main()
