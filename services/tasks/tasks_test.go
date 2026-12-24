package tasks

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

var monday = time.Date(2026, 6, 1, 9, 44, 0, 0, time.FixedZone("CDT", -5*3600))

type clock struct{ t time.Time }

func (c *clock) now() time.Time          { return c.t }
func (c *clock) advance(d time.Duration) { c.t = c.t.Add(d) }

func rules(t *testing.T) *Rules {
	r, err := LoadRules("../../platform/tasks/rules.json")
	if err != nil {
		t.Fatal(err)
	}
	return r
}

func roster(t *testing.T) *Roster {
	r, err := LoadRoster("../../platform/tasks/roster.json")
	if err != nil {
		t.Fatal(err)
	}
	return r
}

func store(t *testing.T) (*Store, *clock, string) {
	path := filepath.Join(t.TempDir(), "tasks.jsonl")
	s, err := Open(path, rules(t), roster(t), []byte("lab-task-service-key"))
	if err != nil {
		t.Fatal(err)
	}
	c := &clock{monday}
	s.Now = c.now
	t.Cleanup(func() { s.Close() })
	return s, c, path
}

// Two actions, two questions; the right answers are option 2 and option 0.
const pack = `{"hash":"fe4ef988","actions":[{"says":"move 500"},{"says":"tell web customers"}],
 "questions":[{"id":"q1","preparation":"PREP-T","options":["move 1,000","move back","move 500"]},
              {"id":"q2","preparation":"PREP-P","options":["tell web customers","tell 4 days","tell marketplace"]}]}`

var preps = []Preparation{{"PREP-T", "transfer-inventory", "h1"}, {"PREP-P", "publish-delivery-promise", "h2"}}

func request(t *testing.T, s *Store, role string) string {
	id, err := s.RequestApproval("PROMO-20260601-HOME-114", role, json.RawMessage(pack), []int{2, 0},
		monday.Add(time.Hour).Format(time.RFC3339), preps)
	if err != nil {
		t.Fatal(err)
	}
	return id
}

func TestTheSameRequestCreatesOneTask(t *testing.T) {
	s, _, _ := store(t)
	if a, b := request(t, s, "transportation-approver"), request(t, s, "transportation-approver"); a != b {
		t.Fatalf("a retried request created %s and %s", a, b)
	}
}

func TestATapThreeSecondsAfterOpeningIsRefused(t *testing.T) {
	s, c, _ := store(t)
	id := request(t, s, "transportation-approver")
	if _, err := s.View(id, "tom.becker"); err != nil {
		t.Fatal(err)
	}
	c.advance(3 * time.Second)
	out, err := s.Approve(id, "tom.becker", map[string]int{"q1": 2, "q2": 0})
	if err != nil || out.OK || out.Code != "too-fast" ||
		out.Message != "approved 3 seconds after opening; this evidence needs at least 40 seconds" {
		t.Fatalf("got %+v %v", out, err)
	}
}

func TestWrongAnswersAreRefusedAndRightOnesSigned(t *testing.T) {
	s, c, _ := store(t)
	id := request(t, s, "transportation-approver")
	s.View(id, "tom.becker")
	c.advance(2 * time.Minute)
	out, _ := s.Approve(id, "tom.becker", map[string]int{"q1": 0, "q2": 0})
	if out.OK || out.Code != "attestation" || !strings.HasPrefix(out.Message, "q1 answered wrongly") {
		t.Fatalf("got %+v", out)
	}
	out, err := s.Approve(id, "tom.becker", map[string]int{"q1": 2, "q2": 0})
	if err != nil || !out.OK || len(out.Tokens) != 2 {
		t.Fatalf("got %+v %v", out, err)
	}
	if task, _ := s.Get(id); task.Status != "approved" || task.DecidedBy != "tom.becker" {
		t.Fatalf("task is %+v", task)
	}
}

func TestOnePersonCannotApproveTheSameDecisionInTwoRoles(t *testing.T) {
	s, c, _ := store(t)
	a, b := request(t, s, "transportation-approver"), request(t, s, "merchandising-approver")
	for _, id := range []string{a, b} {
		s.View(id, "marcus.hale")
	}
	c.advance(2 * time.Minute)
	if out, _ := s.Approve(a, "marcus.hale", map[string]int{"q1": 2, "q2": 0}); !out.OK {
		t.Fatalf("first approval refused: %+v", out)
	}
	out, _ := s.Approve(b, "marcus.hale", map[string]int{"q1": 2, "q2": 0})
	if out.OK || out.Code != "twice" {
		t.Fatalf("second approval: %+v", out)
	}
}

func TestOnlyRoleHoldersMayOpenTheEvidence(t *testing.T) {
	s, _, _ := store(t)
	id := request(t, s, "transportation-approver")
	if _, err := s.View(id, "sam.okafor"); err == nil || err.(*Error).Code != "not-eligible" {
		t.Fatalf("got %v", err)
	}
}

func TestRemindersGoToTheDelegateOfSomeoneAway(t *testing.T) {
	s, c, _ := store(t)
	request(t, s, "transportation-approver")
	s.SetAway("tom.becker", monday.Add(8*time.Hour), "marcus.hale")
	c.advance(31 * time.Minute)
	sent, err := s.Tick()
	if err != nil || len(sent) != 1 || sent[0].Fraction != 0.5 {
		t.Fatalf("got %+v %v", sent, err)
	}
	if to, _ := json.Marshal(sent[0].To); string(to) != `["marcus.hale"]` {
		t.Fatalf("reminded %s", to)
	}
	c.advance(18 * time.Minute)
	if sent, _ := s.Tick(); len(sent) != 1 || sent[0].Fraction != 0.8 {
		t.Fatalf("got %+v", sent)
	}
	if sent, _ := s.Tick(); len(sent) != 0 {
		t.Fatalf("reminded twice: %+v", sent)
	}
}

func TestAnEscalationCancelsApprovalsAndPagesTheLeadIfUnclaimed(t *testing.T) {
	s, c, _ := store(t)
	a := request(t, s, "transportation-approver")
	e, err := s.Escalate("PROMO-20260601-HOME-114", "merchandising-planners", "approval not given within PT1H",
		json.RawMessage(`{"case":"PROMO-20260601-HOME-114"}`))
	if err != nil {
		t.Fatal(err)
	}
	if task, _ := s.Get(a); task.Status != "cancelled" {
		t.Fatalf("approval is %s", task.Status)
	}
	c.advance(30 * time.Minute)
	sent, _ := s.Tick()
	if len(sent) != 1 || sent[0].Kind != "paged" || sent[0].To != "elena.ruiz" {
		t.Fatalf("got %+v", sent)
	}
	if err := s.Resolve(e, "elena.ruiz", "done"); err == nil {
		t.Fatal("resolved without claiming")
	}
	if err := s.Claim(e, "elena.ruiz"); err != nil {
		t.Fatal(err)
	}
	if err := s.Resolve(e, "elena.ruiz", "planners moved 300 units by hand"); err != nil {
		t.Fatal(err)
	}
}

func TestTheJournalReplaysToTheSameTasks(t *testing.T) {
	s, c, path := store(t)
	id := request(t, s, "transportation-approver")
	s.View(id, "tom.becker")
	c.advance(time.Minute)
	s.Approve(id, "tom.becker", map[string]int{"q1": 2, "q2": 0})
	records, err := ReadJournal(path)
	if err != nil {
		t.Fatal(err)
	}
	tasks, _, err := Replay(records)
	if err != nil || tasks[id].Status != "approved" {
		t.Fatalf("replayed %+v %v", tasks[id], err)
	}
}

func TestTheReportFlagsARubberStamp(t *testing.T) {
	s, c, path := store(t)
	for i := 0; i < 12; i++ {
		id, _ := s.RequestApproval("C-"+string(rune('A'+i)), "transportation-approver", json.RawMessage(
			`{"hash":"h`+string(rune('A'+i))+`","actions":[{}],"questions":[{"id":"q1","options":["a","b"]}]}`),
			[]int{0}, monday.Add(time.Hour).Format(time.RFC3339), []Preparation{{"P" + string(rune('A'+i)), "transfer-inventory", "h"}})
		s.View(id, "tom.becker")
		c.advance(31 * time.Second)
		s.Approve(id, "tom.becker", map[string]int{"q1": 0})
	}
	records, _ := ReadJournal(path)
	lines := Report(records, rules(t))
	if len(lines) != 1 || len(lines[0].Flags) != 1 || lines[0].Flags[0] != "approves 100% of 12 decisions in a median 31 seconds" {
		t.Fatalf("got %+v", lines)
	}
}

func TestSignedApprovalsMatchTheLab(t *testing.T) {
	// The same claims signed by tools/harrowquay_tools/tokens.py with the lab key.
	want := "eyJhbGciOiJIUzI1NiIsImtpZCI6ImVmODBkMTBjNjgxODJiYTgiLCJ0eXAiOiJKV1QifQ.eyJhdWQiOiJjYXBhYmlsaXR5LWdhdGV3YXkiLCJjYXBhYmlsaXR5IjoidHJhbnNmZXItaW52ZW50b3J5IiwiY2FzZSI6IkMtMSIsImV2aWRlbmNlIjoiZGVmIiwiZXhwIjoxNzgwMzI1NzAwLCJpYXQiOjE3ODAzMjIxMDAsInBhcmFtcyI6ImFiYyIsInByZXBhcmF0aW9uIjoiUFJFUC0xIiwicm9sZSI6InRyYW5zcG9ydGF0aW9uLWFwcHJvdmVyIiwic3ViIjoidG9tLmJlY2tlciJ9.VwKxz2_eeGPk-agyxlEn0ND7AO3GTODqHB5l4k6MagU"
	got := Sign(map[string]any{"sub": "tom.becker", "role": "transportation-approver", "aud": "capability-gateway",
		"case": "C-1", "capability": "transfer-inventory", "preparation": "PREP-1", "params": "abc", "evidence": "def",
		"iat": 1780322100, "exp": 1780325700}, []byte("lab-task-service-key"))
	if got != want {
		t.Fatalf("token differs from the lab's:\n%s\n%s", got, want)
	}
}

func TestTheHTTPApprovalRefusesWithUnprocessableEntity(t *testing.T) {
	s, _, path := store(t)
	id := request(t, s, "transportation-approver")
	srv := httptest.NewServer(Handler(s, path))
	defer srv.Close()
	get, _ := http.NewRequest("GET", srv.URL+"/v1/tasks/"+id+"/evidence", nil)
	get.Header.Set("X-Harrowquay-Person", "tom.becker")
	if r, err := http.DefaultClient.Do(get); err != nil || r.StatusCode != 200 {
		t.Fatalf("evidence: %v %v", r, err)
	}
	post, _ := http.NewRequest("POST", srv.URL+"/v1/tasks/"+id+"/approve", strings.NewReader(`{"answers":{"q1":2,"q2":0}}`))
	post.Header.Set("X-Harrowquay-Person", "tom.becker")
	r, err := http.DefaultClient.Do(post)
	if err != nil || r.StatusCode != http.StatusUnprocessableEntity {
		t.Fatalf("approve: %v %v", r, err)
	}
}

func TestThePythonLabsJournalReplays(t *testing.T) {
	records, err := ReadJournal("../../build/humans/tasks.jsonl")
	if err != nil {
		t.Skip("run `make humans` first to produce the lab's journal")
	}
	tasks, _, err := Replay(records)
	if err != nil || len(tasks) == 0 {
		t.Fatalf("replayed %d tasks: %v", len(tasks), err)
	}
}
