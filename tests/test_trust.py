"""Chapter 19: identities, grants and secrets, from one inventory."""

import json
import shutil
from datetime import datetime, timedelta

import pytest
import yaml

from harrowquay_tools import trust
from harrowquay_tools.gateway import ROOT
from harrowquay_tools.tasks import TaskError
from harrowquay_tools.tokens import TokenError, kid, sign, verify

CASE = "PROMO-20260601-HOME-114"


def edited(tmp_path, rel, change):
    root = tmp_path / "repo"
    for d in ("platform", "decisions", "capabilities", "schemas", "services", "tools"):
        shutil.copytree(ROOT / d, root / d, ignore=shutil.ignore_patterns("__pycache__"))
    (root / "docs").mkdir()
    shutil.copy(ROOT / "docs/access.md", root / "docs/access.md")
    path = root / rel
    if change is not None:
        doc = yaml.safe_load(path.read_text())
        change(doc)
        path.write_text(yaml.safe_dump(doc, sort_keys=False))
    return root


def problems(root):
    """Checks other than staleness of the rendered files, which any edit makes stale."""
    return [e for e in trust.check(root) if "out of date" not in e]


# ------------------------------------------------------------------ the inventory as it stands
def test_the_inventory_is_consistent_and_the_rendered_files_current():
    assert trust.check() == []


def test_every_secret_reference_on_the_platform_is_found():
    assert set(trust.references()) == {"os.environ/LITELLM_MASTER_KEY", "os.environ/LITELLM_DATABASE_URL",
                                       "${secrets:hq-enterprise/estate-cdc:", "HARROWQUAY_TASKS_KEY"}


def test_a_new_secret_reference_that_is_not_inventoried_fails(tmp_path):
    root = edited(tmp_path, "platform/models/catalog.yaml", None)
    (root / "platform/models/extra.yaml").write_text("apiKey: os.environ/PRICING_FEED_KEY\n")
    assert problems(root) == ["platform/models/extra.yaml: refers to os.environ/PRICING_FEED_KEY, "
                              "which is not in the secret inventory"]


# ------------------------------------------------------------------ least privilege
def test_an_agent_may_not_hold_system_credentials(tmp_path):
    def change(d):
        next(s for s in d["secrets"] if s["name"] == "tms-api")["readers"].append("freight-agent")
    found = problems(edited(tmp_path, "platform/trust/secrets.yaml", change))
    assert "secret tms-api: only the capability gateway may hold system credentials" in found
    assert any(e.startswith("secret tms-api: freight-agent is an agent") for e in found)


def test_an_agent_may_not_read_another_agents_model_key(tmp_path):
    def change(d):
        next(s for s in d["secrets"] if s["name"] == "model-key-freight-agent")["readers"].append("promo-rebalance-agent")
    found = problems(edited(tmp_path, "platform/trust/secrets.yaml", change))
    assert "freight-agent: needs a model key that only it can read (model-key-freight-agent)" in found


def test_an_agent_that_asks_no_helpers_gets_no_delegation_key(tmp_path):
    def change(d):
        next(s for s in d["secrets"] if s["name"] == "a2a-delegations")["readers"].append("replenishment-agent")
    assert problems(edited(tmp_path, "platform/trust/secrets.yaml", change)) == [
        "secret a2a-delegations: replenishment-agent asks no helpers, so it needs no delegation key"]


def test_lifetimes_are_bounded(tmp_path):
    def change(d):
        next(s for s in d["secrets"] if s["name"] == "ledger-db")["ttl"] = "48h"
        next(s for s in d["secrets"] if s["name"] == "litellm-master-key")["rotateDays"] = 365
    assert problems(edited(tmp_path, "platform/trust/secrets.yaml", change)) == [
        "secret ledger-db: a dynamic secret needs a ttl of at most 24h",
        "secret litellm-master-key: rotate at least every 90 days"]


def test_every_system_the_capabilities_call_has_credentials(tmp_path):
    def change(d):
        d["secrets"] = [s for s in d["secrets"] if s["name"] != "stores-api"]
    assert problems(edited(tmp_path, "platform/trust/secrets.yaml", change)) == [
        "system stores: capabilities call it but no credentials are in the inventory"]


# ------------------------------------------------------------------ people
def test_whoever_changes_the_rules_may_not_approve_under_them(tmp_path):
    def change(d):
        d["people"]["priya.nair"].append("merchandising-approver")
    assert problems(edited(tmp_path, "platform/gateway/people.yaml", change)) == [
        "priya.nair: holds platform-admin and merchandising-approver; whoever can change the platform's rules "
        "may not approve the decisions made under them"]


def test_a_role_nobody_uses_and_a_role_nobody_holds_both_fail(tmp_path):
    def change(d):
        d["people"]["tom.becker"] = ["freight-approver"]
    found = problems(edited(tmp_path, "platform/gateway/people.yaml", change))
    assert "tom.becker: holds freight-approver, which no contract or platform rule uses" in found
    assert "role transportation-approver: nobody holds it" not in found       # marcus.hale still does


@pytest.fixture(scope="module")
def leaver(tmp_path_factory):
    return trust.leaver_replay(tmp_path_factory.mktemp("leaver"))


def test_roles_are_checked_at_commit_so_a_leavers_approval_dies_with_them(leaver):
    c = leaver.cases.get(CASE)
    assert c.state == "escalated"
    assert c.reason == "publish-delivery-promise refused: tom.becker does not hold the role transportation-approver"
    assert not [e for e in leaver.ledger.entries() if e["caseId"] == CASE and e["outcome"] == "committed"]


def test_nothing_moved_after_the_leavers_approval(leaver):
    held = leaver.estate.conn.execute("SELECT COALESCE(SUM(held), 0) FROM stock").fetchone()[0]
    assert held == 0
    assert leaver.estate.delivery_promise("HOME-114", "web")["extendDays"] == 0


def test_a_leaver_cannot_open_a_task(leaver):
    task = next(iter(leaver.tasks.tasks))
    with pytest.raises(TaskError, match="tom.becker does not hold the role"):
        leaver.tasks.view(task, "tom.becker")


# ------------------------------------------------------------------ keys rotate
def test_a_token_names_its_key_and_a_keyring_accepts_old_and_new():
    old, new = b"key-2026-05", b"key-2026-06"
    now = datetime.fromisoformat("2026-06-01T09:00:00-05:00")
    claims = {"sub": "x", "aud": "capability-gateway", "exp": int((now + timedelta(minutes=5)).timestamp())}
    token = sign(claims, old)
    header = json.loads(__import__("base64").urlsafe_b64decode(token.split(".")[0] + "=="))
    assert header["kid"] == kid(old)
    assert verify(token, [new, old], "capability-gateway", now)["sub"] == "x"          # during rotation
    with pytest.raises(TokenError, match="signed with a key that is not accepted"):
        verify(token, [new], "capability-gateway", now)                               # after the old key is dropped
    assert json.loads(__import__("base64").urlsafe_b64decode(sign(claims, [new, old]).split(".")[0] + "=="))["kid"] \
        == kid(new)                                                                     # signing uses the newest


# ------------------------------------------------------------------ what is rendered
def test_every_workload_gets_exactly_one_spire_registration():
    docs = list(yaml.safe_load_all((ROOT / "platform/trust/spire/cluster-spiffe-ids.yaml").read_text()))
    assert sorted(d["spec"]["spiffeIDTemplate"] for d in docs) == sorted(w["id"] for w in trust.identities().values())
    assert all(d["spec"]["podSelector"]["matchLabels"]["app.kubernetes.io/name"] for d in docs)


def test_openbao_roles_are_bound_to_one_spiffe_id_and_short_lived():
    roles = json.loads((ROOT / "platform/trust/openbao/jwt-roles.json").read_text())
    gw = roles["capability-gateway"]
    assert gw["bound_subject"] == "spiffe://harrowquay.platform/ns/hq-capability/sa/capability-gateway"
    assert gw["token_ttl"] == "15m" and gw["token_policies"] == ["capability-gateway"]
    policy = (ROOT / "platform/trust/openbao/policies/freight-agent.hcl").read_text()
    assert 'path "secret/data/harrowquay/models/keys/freight-agent"' in policy and "systems" not in policy


def test_keycloak_has_the_roles_contracts_name_and_short_tokens():
    realm = json.loads((ROOT / "platform/trust/keycloak-realm.json").read_text())
    assert {r["name"] for r in realm["roles"]["realm"]} == {"merchandising-approver", "transportation-approver",
                                                            "suspend-decisions", "platform-admin"}
    assert realm["accessTokenLifespan"] == 300


def test_the_access_review_reads_from_the_repository():
    text = (ROOT / "docs/access.md").read_text()
    row = next(l for l in text.splitlines() if "sa/promo-rebalance-agent" in l)
    assert "transfer-inventory (prepare)" in row and "get-freight-options" not in row and "commit" not in row
    assert "get-freight-options (read)" in next(l for l in text.splitlines() if "sa/freight-agent" in l)
