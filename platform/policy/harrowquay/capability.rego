# The capability gateway's policy, for Open Policy Agent. Chapter 11.
#
# The same rules as the reference evaluator in tools/harrowquay_tools/policy.py, which is the
# specification. Every case in platform/policy/conformance.json must get the same answer
# from both: `make policy-conformance`.
#
# Input:  {"contract": "<decision contract id>", "request": <ActionRequest>,
#          "context": {<fact>: <confidence>}, "caseTotals": {<param>: <committed so far>}}
# Data:   data.harrowquay.contracts[<id>], compiled from each decision contract (platform/policy/data.json)
# Query:  data.harrowquay.capability.allow, and data.harrowquay.capability.deny for the reasons
package harrowquay.capability

import rego.v1

default allow := false

allow if count(deny) == 0

c := data.harrowquay.contracts[input.contract]

req := input.request

cls := req.spec.class

params := object.get(req.spec, "parameters", {})

cap := c.capabilities[req.spec.capability]

deny contains "no decision contract is in force for this caller" if not c

deny contains msg if {
	object.get(req.metadata, "contractVersion", "") != c.version
	msg := sprintf("request names contract version %v, in force is %v", [object.get(req.metadata, "contractVersion", ""), c.version])
}

deny contains msg if {
	c
	not cap
	msg := sprintf("%v is not a capability of %v", [req.spec.capability, c.contract])
}

deny contains msg if {
	not cls in cap.classes
	msg := sprintf("%v is not allowed on %v under %v", [cls, req.spec.capability, c.contract])
}

# Limits on each call (prepare and commit).
deny contains msg if {
	cls != "read"
	some param, _ in cap.limits
	not param in object.keys(params)
	msg := sprintf("%v is required to check its limit", [param])
}

deny contains msg if {
	cls != "read"
	some param, limit in cap.limits
	params[param] > limit
	msg := sprintf("%v %v exceeds limit %v", [param, params[param], limit])
}

# Limits on the whole case, context minimums, approvals and intent: commits only.
deny contains msg if {
	cls == "commit"
	some param, case_max in c.caseLimits
	value := params[param]
	total := object.get(object.get(input, "caseTotals", {}), param, 0) + value
	total > case_max
	msg := sprintf("case total %v would be %v, over the case limit %v", [param, total, case_max])
}

deny contains msg if {
	cls == "commit"
	some fact, _ in c.contextMinimums
	not fact in object.keys(object.get(input, "context", {}))
	msg := sprintf("%v is missing from the context", [fact])
}

deny contains msg if {
	cls == "commit"
	some fact, minimum in c.contextMinimums
	input.context[fact] < minimum
	msg := sprintf("%v %v is below the contract minimum %v", [fact, input.context[fact], minimum])
}

deny contains msg if {
	cls == "commit"
	c.autonomyLevel <= 3
	given := {a.role | some a in object.get(req.spec, "approvals", [])}
	some role in c.approvers
	not role in given
	msg := sprintf("approval from %v is required at Level %v", [role, c.autonomyLevel])
}

deny contains "a commit must reference the intent it carries out" if {
	cls == "commit"
	object.get(req.spec, "intentRef", "") == ""
}
