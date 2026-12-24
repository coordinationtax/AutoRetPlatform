package cases

import (
	"bytes"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

func store(t *testing.T) (*Store, string) {
	t.Helper()
	life, err := LoadLifecycle("../../platform/cases/lifecycle.json")
	if err != nil {
		t.Fatal(err)
	}
	path := filepath.Join(t.TempDir(), "cases.jsonl")
	s, err := Open(path, life)
	if err != nil {
		t.Fatal(err)
	}
	clock := time.Date(2026, 6, 1, 8, 6, 0, 0, time.FixedZone("CDT", -5*3600))
	s.Now = func() time.Time { clock = clock.Add(time.Minute); return clock }
	t.Cleanup(func() { s.Close() })
	return s, path
}

var trigger = Trigger{ID: "/estate/oms/3", Type: "retail.oms.order.reserved", Time: "2026-06-01T08:06:00-05:00", Subject: "ORD-00003"}

func TestOneCasePerEvent(t *testing.T) {
	s, _ := store(t)
	c, created, _ := s.OpenCase("PROMO-20260601-HOME-114", "DC-PROMO-REBAL", "AR-PROMO-REBAL-001", trigger)
	if !created || c.State != "opened" {
		t.Fatalf("first open: created %v state %s", created, c.State)
	}
	again, created, _ := s.OpenCase("PROMO-20260601-HOME-114", "DC-PROMO-REBAL", "AR-PROMO-REBAL-001", trigger)
	if created || again.ID != c.ID {
		t.Fatal("the same event opened a second case")
	}
	next := trigger
	next.ID = "/estate/oms/4"
	attached, created, _ := s.OpenCase("PROMO-20260601-HOME-114", "DC-PROMO-REBAL", "AR-PROMO-REBAL-001", next)
	if created || len(attached.Events) != 1 {
		t.Fatalf("a later event for an open case should attach: %+v", attached.Events)
	}
}

func TestTheLifecycleIsEnforcedAndStampsTheClock(t *testing.T) {
	s, _ := store(t)
	s.OpenCase("C-1", "DC-PROMO-REBAL", "AR-PROMO-REBAL-001", trigger)
	if _, err := s.Transition("C-1", "committing", "", ""); err == nil || !strings.Contains(err.Error(), "cannot move to committing") {
		t.Fatalf("skipping states should be refused, got %v", err)
	}
	for _, to := range []string{"gathering-context", "deciding", "awaiting-approval", "committing", "verifying"} {
		if _, err := s.Transition("C-1", to, "", ""); err != nil {
			t.Fatal(err)
		}
	}
	if _, err := s.Transition("C-1", "closed", "", ""); err == nil {
		t.Fatal("closing without an outcome should be refused")
	}
	c, err := s.Transition("C-1", "closed", "verified", "")
	if err != nil {
		t.Fatal(err)
	}
	for _, stamp := range []string{"change_observed", "event_registered", "context_ready", "decision_made", "actions_committed", "outcome_verified"} {
		if c.Stamps[stamp] == "" {
			t.Fatalf("missing stamp %s: %v", stamp, c.Stamps)
		}
	}
	if _, err := s.Transition("C-1", "escalated", "", ""); err == nil {
		t.Fatal("a closed case cannot be escalated")
	}
}

func TestARetriedTransitionIsHarmless(t *testing.T) {
	s, path := store(t)
	s.OpenCase("C-1", "DC-PROMO-REBAL", "AR-PROMO-REBAL-001", trigger)
	s.Transition("C-1", "gathering-context", "", "")
	s.Transition("C-1", "gathering-context", "", "")
	records, _ := ReadJournal(path)
	if len(records) != 2 {
		t.Fatalf("%d records, want 2", len(records))
	}
}

func TestTheServiceAnswersWithStatusCodes(t *testing.T) {
	s, _ := store(t)
	srv := httptest.NewServer(Handler(s))
	defer srv.Close()
	body, _ := json.Marshal(map[string]any{"id": "C-1", "decision": "DC-PROMO-REBAL", "requirement": "AR-PROMO-REBAL-001", "trigger": trigger})
	if r, _ := http.Post(srv.URL+"/v1/cases", "application/json", bytes.NewReader(body)); r.StatusCode != http.StatusCreated {
		t.Fatalf("open: %s", r.Status)
	}
	if r, _ := http.Post(srv.URL+"/v1/cases", "application/json", bytes.NewReader(body)); r.StatusCode != http.StatusOK {
		t.Fatalf("open again: %s", r.Status)
	}
	if r, _ := http.Post(srv.URL+"/v1/cases/C-1/transitions", "application/json", strings.NewReader(`{"to":"verifying"}`)); r.StatusCode != http.StatusConflict {
		t.Fatalf("invalid transition: %s", r.Status)
	}
	if r, _ := http.Get(srv.URL + "/v1/cases/C-2"); r.StatusCode != http.StatusNotFound {
		t.Fatalf("missing case: %s", r.Status)
	}
}
