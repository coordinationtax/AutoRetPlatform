// Package cases is the Harrowquay case service: one record per decision, its lifecycle and
// its decision clock. Chapter 13.
//
// The service keeps an append-only journal of JSON records, one per line, in the same format
// as the Python lab (tools/harrowquay_tools/cases.py), and every case is the replay of its
// records. The lifecycle is read from platform/cases/lifecycle.json.
package cases

import (
	"bufio"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"sync"
	"time"
)

// Lifecycle is the allowed states, transitions and clock stamps.
type Lifecycle struct {
	Initial string `json:"initial"`
	States  map[string]struct {
		Next     []string `json:"next"`
		Outcomes []string `json:"outcomes"`
	} `json:"states"`
	Stamps map[string]string `json:"stamps"`
}

// LoadLifecycle reads a lifecycle file.
func LoadLifecycle(path string) (*Lifecycle, error) {
	data, err := os.ReadFile(path)
	if err != nil {
		return nil, err
	}
	var l Lifecycle
	if err := json.Unmarshal(data, &l); err != nil {
		return nil, err
	}
	if _, ok := l.States[l.Initial]; !ok {
		return nil, fmt.Errorf("initial state %q is not a state", l.Initial)
	}
	return &l, nil
}

// Trigger is the business event that opened a case.
type Trigger struct {
	ID      string `json:"id"`
	Type    string `json:"type"`
	Time    string `json:"time"`
	Subject string `json:"subject"`
}

// EventRef names an event attached to an open case.
type EventRef struct {
	ID   string `json:"id"`
	Type string `json:"type"`
}

// Record is one line of the journal.
type Record struct {
	Seq         int       `json:"seq"`
	At          string    `json:"at"`
	Case        string    `json:"case"`
	Kind        string    `json:"kind"`
	Decision    string    `json:"decision,omitempty"`
	Requirement string    `json:"requirement,omitempty"`
	Trigger     *Trigger  `json:"trigger,omitempty"`
	To          string    `json:"to,omitempty"`
	Outcome     string    `json:"outcome,omitempty"`
	Reason      string    `json:"reason,omitempty"`
	Event       *EventRef `json:"event,omitempty"`
}

// Case is the current view of one case.
type Case struct {
	ID          string            `json:"id"`
	Decision    string            `json:"decision"`
	Requirement string            `json:"requirement"`
	Trigger     Trigger           `json:"trigger"`
	State       string            `json:"state"`
	Outcome     string            `json:"outcome,omitempty"`
	Reason      string            `json:"reason,omitempty"`
	Stamps      map[string]string `json:"stamps"`
	Events      []EventRef        `json:"events"`
}

// Error is a refusal with a stable code.
type Error struct{ Code, Message string }

func (e *Error) Error() string { return e.Message }

func (l *Lifecycle) check(from, to, outcome string) error {
	allowed := false
	for _, n := range l.States[from].Next {
		allowed = allowed || n == to
	}
	if !allowed {
		return &Error{"invalid-transition", fmt.Sprintf("a case in %s cannot move to %s", from, to)}
	}
	outcomes := l.States[to].Outcomes
	if len(outcomes) > 0 {
		for _, o := range outcomes {
			if o == outcome {
				return nil
			}
		}
		return &Error{"invalid-outcome", fmt.Sprintf("a case moving to %s needs an outcome", to)}
	}
	if outcome != "" {
		return &Error{"invalid-outcome", fmt.Sprintf("%s takes no outcome", to)}
	}
	return nil
}

// Replay rebuilds every case from journal records, refusing any record the lifecycle forbids.
func Replay(records []Record, l *Lifecycle) (map[string]*Case, error) {
	cases := map[string]*Case{}
	for _, r := range records {
		switch r.Kind {
		case "opened":
			cases[r.Case] = &Case{ID: r.Case, Decision: r.Decision, Requirement: r.Requirement, Trigger: *r.Trigger,
				State: l.Initial, Stamps: map[string]string{"change_observed": r.Trigger.Time, "event_registered": r.At},
				Events: []EventRef{}}
		case "transition":
			c, ok := cases[r.Case]
			if !ok {
				return nil, fmt.Errorf("record %d: no case %s", r.Seq, r.Case)
			}
			if err := l.check(c.State, r.To, r.Outcome); err != nil {
				return nil, fmt.Errorf("record %d: %w", r.Seq, err)
			}
			c.State, c.Outcome, c.Reason = r.To, r.Outcome, r.Reason
			stamp, ok := l.Stamps[r.To+":"+r.Outcome]
			if !ok {
				stamp = l.Stamps[r.To]
			}
			if _, done := c.Stamps[stamp]; stamp != "" && !done {
				c.Stamps[stamp] = r.At
			}
		case "attached":
			if c, ok := cases[r.Case]; ok {
				c.Events = append(c.Events, *r.Event)
			}
		}
	}
	return cases, nil
}

// ReadJournal reads every record of a journal file.
func ReadJournal(path string) ([]Record, error) {
	f, err := os.Open(path)
	if err != nil {
		return nil, err
	}
	defer f.Close()
	var out []Record
	s := bufio.NewScanner(f)
	s.Buffer(make([]byte, 64*1024), 16*1024*1024)
	for s.Scan() {
		if len(s.Bytes()) == 0 {
			continue
		}
		var r Record
		if err := json.Unmarshal(s.Bytes(), &r); err != nil {
			return nil, err
		}
		out = append(out, r)
	}
	return out, s.Err()
}

// Store is the case service's state: a journal file and the cases replayed from it.
type Store struct {
	mu      sync.Mutex
	file    *os.File
	life    *Lifecycle
	records []Record
	cases   map[string]*Case
	Now     func() time.Time
}

// Open opens or creates the journal at path and replays it.
func Open(path string, l *Lifecycle) (*Store, error) {
	records, err := ReadJournal(path)
	if err != nil && !errors.Is(err, os.ErrNotExist) {
		return nil, err
	}
	cases, err := Replay(records, l)
	if err != nil {
		return nil, err
	}
	f, err := os.OpenFile(path, os.O_CREATE|os.O_APPEND|os.O_WRONLY, 0o640)
	if err != nil {
		return nil, err
	}
	return &Store{file: f, life: l, records: records, cases: cases, Now: time.Now}, nil
}

// Close closes the journal.
func (s *Store) Close() error { return s.file.Close() }

func (s *Store) append(r Record) error {
	r.Seq = len(s.records) + 1
	r.At = s.Now().Format(time.RFC3339)
	line, err := json.Marshal(r)
	if err != nil {
		return err
	}
	if _, err := s.file.Write(append(line, '\n')); err != nil {
		return err
	}
	if err := s.file.Sync(); err != nil {
		return err
	}
	s.records = append(s.records, r)
	cases, err := Replay(s.records, s.life)
	s.cases = cases
	return err
}

// OpenCase opens a case for its triggering event. The same event, or the same case id while
// the case is open, never opens a second case; the second returns the first, with created false.
func (s *Store) OpenCase(id, decision, requirement string, t Trigger) (*Case, bool, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	for _, c := range s.cases {
		if c.Trigger.ID == t.ID {
			return c, false, nil
		}
	}
	if c, ok := s.cases[id]; ok {
		if c.State != "closed" && c.State != "escalated" {
			for _, e := range c.Events {
				if e.ID == t.ID {
					return c, false, nil
				}
			}
			if err := s.append(Record{Case: id, Kind: "attached", Event: &EventRef{t.ID, t.Type}}); err != nil {
				return nil, false, err
			}
		}
		return s.cases[id], false, nil
	}
	if err := s.append(Record{Case: id, Kind: "opened", Decision: decision, Requirement: requirement, Trigger: &t}); err != nil {
		return nil, false, err
	}
	return s.cases[id], true, nil
}

// Transition moves a case to another state. Moving to the state it is already in is a no-op,
// so a retried workflow activity is harmless.
func (s *Store) Transition(id, to, outcome, reason string) (*Case, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	c, ok := s.cases[id]
	if !ok {
		return nil, &Error{"not-found", "no case " + id}
	}
	if c.State == to && c.Outcome == outcome {
		return c, nil
	}
	if err := s.life.check(c.State, to, outcome); err != nil {
		return nil, err
	}
	if err := s.append(Record{Case: id, Kind: "transition", To: to, Outcome: outcome, Reason: reason}); err != nil {
		return nil, err
	}
	return s.cases[id], nil
}

// Get returns one case.
func (s *Store) Get(id string) (*Case, bool) {
	s.mu.Lock()
	defer s.mu.Unlock()
	c, ok := s.cases[id]
	return c, ok
}
