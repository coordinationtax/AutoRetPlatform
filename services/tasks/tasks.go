// Package tasks is the Harrowquay human task service: approvals with evidence, and escalations
// that reach someone. Chapter 15.
//
// The service keeps an append-only journal of JSON records, one per line, in the same format as
// the Python lab (tools/harrowquay_tools/tasks.py); every task is the replay of its records. It
// applies the rules in platform/tasks/rules.json and the roster in platform/tasks/roster.json
// (people, their roles, and the escalation queues), and signs approvals the capability gateway
// verifies, naming the hash of the evidence pack the person saw.
//
// The evidence pack is built by the workflow's activity worker, which holds the intent and the
// context; this service stores it, shows it, and checks the answers to its questions.
package tasks

import (
	"bufio"
	"bytes"
	"crypto/hmac"
	"crypto/sha256"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"slices"
	"sort"
	"sync"
	"time"
)

// Rules are the dwell, reminder, paging and flag thresholds.
type Rules struct {
	Dwell struct {
		BaseSeconds      int `json:"baseSeconds"`
		PerActionSeconds int `json:"perActionSeconds"`
	} `json:"dwell"`
	Reminders                    []float64 `json:"reminders"`
	ClaimEscalationWithinSeconds int       `json:"claimEscalationWithinSeconds"`
	Flags                        struct {
		MinimumDecisions           int     `json:"minimumDecisions"`
		ApprovalRateAbove          float64 `json:"approvalRateAbove"`
		MedianDwellBelowSeconds    float64 `json:"medianDwellBelowSeconds"`
		AttestationFailuresAtLeast int     `json:"attestationFailuresAtLeast"`
	} `json:"flags"`
}

// Queue is an escalation queue: who works it, and who is paged.
type Queue struct {
	Members []string `json:"members"`
	Lead    string   `json:"lead"`
}

// Roster is people with their roles, and the queues.
type Roster struct {
	People map[string][]string `json:"people"`
	Queues map[string]Queue    `json:"queues"`
}

func readJSON(path string, v any) error {
	data, err := os.ReadFile(path)
	if err != nil {
		return err
	}
	return json.Unmarshal(data, v)
}

// LoadRules reads rules.json; LoadRoster reads roster.json.
func LoadRules(path string) (*Rules, error)   { var r Rules; return &r, readJSON(path, &r) }
func LoadRoster(path string) (*Roster, error) { var r Roster; return &r, readJSON(path, &r) }

// Preparation is what one signed approval names.
type Preparation struct {
	Preparation string `json:"preparation"`
	Capability  string `json:"capability"`
	ParamsHash  string `json:"paramsHash"`
}

// Pack is an evidence pack. The service reads only what it checks; the rest is kept as sent.
type Pack struct {
	Hash      string            `json:"hash"`
	Actions   []json.RawMessage `json:"actions"`
	Questions []struct {
		ID          string   `json:"id"`
		Preparation string   `json:"preparation"`
		Options     []string `json:"options"`
	} `json:"questions"`
	Reason string `json:"reason,omitempty"`
}

// Record is one line of the journal.
type Record struct {
	Seq          int             `json:"seq"`
	At           string          `json:"at"`
	Kind         string          `json:"kind"`
	Task         string          `json:"task,omitempty"`
	Case         string          `json:"case,omitempty"`
	TaskKind     string          `json:"taskKind,omitempty"`
	Target       string          `json:"target,omitempty"`
	Deadline     string          `json:"deadline,omitempty"`
	Pack         json.RawMessage `json:"pack,omitempty"`
	Key          []int           `json:"key,omitempty"`
	Preparations []Preparation   `json:"preparations,omitempty"`
	Person       string          `json:"person,omitempty"`
	Reason       string          `json:"reason,omitempty"`
	Code         string          `json:"code,omitempty"`
	Message      string          `json:"message,omitempty"`
	DwellSeconds *int            `json:"dwellSeconds,omitempty"`
	Fraction     float64         `json:"fraction,omitempty"`
	To           any             `json:"to,omitempty"`
	Until        string          `json:"until,omitempty"`
	Delegate     string          `json:"delegate,omitempty"`
}

// Task is the current view of one task.
type Task struct {
	ID           string            `json:"id"`
	Case         string            `json:"case"`
	Kind         string            `json:"kind"`
	Target       string            `json:"target"`
	Created      string            `json:"created"`
	Deadline     string            `json:"deadline,omitempty"`
	Pack         json.RawMessage   `json:"pack"`
	Preparations []Preparation     `json:"preparations,omitempty"`
	Status       string            `json:"status"`
	Viewed       map[string]string `json:"viewed"`
	DecidedBy    string            `json:"decidedBy,omitempty"`
	DecidedAt    string            `json:"decidedAt,omitempty"`
	Reason       string            `json:"reason,omitempty"`
	Reminders    []float64         `json:"reminders,omitempty"`
	Paged        bool              `json:"paged,omitempty"`
	ClaimedBy    string            `json:"claimedBy,omitempty"`
	key          []int
	pack         Pack
}

// Away is a person's absence and who answers for them.
type Away struct{ Until, Delegate string }

// Replay builds every task, and everyone who is away, from the journal's records.
func Replay(records []Record) (map[string]*Task, map[string]Away, error) {
	tasks, away := map[string]*Task{}, map[string]Away{}
	for _, r := range records {
		if r.Kind == "away" {
			away[r.Person] = Away{r.Until, r.Delegate}
			continue
		}
		if r.Kind == "created" {
			t := &Task{ID: r.Task, Case: r.Case, Kind: r.TaskKind, Target: r.Target, Created: r.At,
				Deadline: r.Deadline, Pack: r.Pack, Preparations: r.Preparations, Status: "open",
				Viewed: map[string]string{}, key: r.Key}
			if err := json.Unmarshal(r.Pack, &t.pack); err != nil {
				return nil, nil, fmt.Errorf("record %d: pack: %w", r.Seq, err)
			}
			tasks[r.Task] = t
			continue
		}
		t, ok := tasks[r.Task]
		if !ok {
			return nil, nil, fmt.Errorf("record %d: no task %s", r.Seq, r.Task)
		}
		switch r.Kind {
		case "viewed":
			if _, seen := t.Viewed[r.Person]; !seen {
				t.Viewed[r.Person] = r.At
			}
		case "approved", "rejected", "resolved", "cancelled":
			t.Status, t.DecidedBy, t.DecidedAt, t.Reason = r.Kind, r.Person, r.At, r.Reason
		case "reminded":
			t.Reminders = append(t.Reminders, r.Fraction)
		case "paged":
			t.Paged = true
		case "claimed":
			t.ClaimedBy = r.Person
		case "refused":
		default:
			return nil, nil, fmt.Errorf("record %d: unknown kind %q", r.Seq, r.Kind)
		}
	}
	return tasks, away, nil
}

// ReadJournal reads every record of a journal file.
func ReadJournal(path string) ([]Record, error) {
	f, err := os.Open(path)
	if err != nil {
		return nil, err
	}
	defer f.Close()
	var out []Record
	sc := bufio.NewScanner(f)
	sc.Buffer(make([]byte, 1<<20), 16<<20)
	for sc.Scan() {
		if len(sc.Bytes()) == 0 {
			continue
		}
		var r Record
		if err := json.Unmarshal(sc.Bytes(), &r); err != nil {
			return nil, fmt.Errorf("line %d: %w", len(out)+1, err)
		}
		out = append(out, r)
	}
	return out, sc.Err()
}

// Error is a refusal with a stable code.
type Error struct{ Code, Message string }

func (e *Error) Error() string { return e.Message }

// Store is the task service over one journal.
type Store struct {
	mu      sync.Mutex
	f       *os.File
	records []Record
	tasks   map[string]*Task
	away    map[string]Away
	rules   *Rules
	roster  *Roster
	key     []byte
	Now     func() time.Time
}

// Open replays a journal (created if missing) and appends to it.
func Open(path string, rules *Rules, roster *Roster, signingKey []byte) (*Store, error) {
	if _, err := os.Stat(path); errors.Is(err, os.ErrNotExist) {
		if err := os.WriteFile(path, nil, 0o600); err != nil {
			return nil, err
		}
	}
	records, err := ReadJournal(path)
	if err != nil {
		return nil, err
	}
	tasks, away, err := Replay(records)
	if err != nil {
		return nil, err
	}
	f, err := os.OpenFile(path, os.O_APPEND|os.O_WRONLY, 0o600)
	if err != nil {
		return nil, err
	}
	return &Store{f: f, records: records, tasks: tasks, away: away, rules: rules, roster: roster,
		key: signingKey, Now: time.Now}, nil
}

// Close closes the journal.
func (s *Store) Close() error { return s.f.Close() }

func (s *Store) append(r Record) error {
	r.Seq = len(s.records) + 1
	r.At = s.Now().Format(time.RFC3339Nano)
	line, err := json.Marshal(r)
	if err != nil {
		return err
	}
	if _, err := s.f.Write(append(line, '\n')); err != nil {
		return err
	}
	if err := s.f.Sync(); err != nil {
		return err
	}
	s.records = append(s.records, r)
	tasks, away, err := Replay(s.records)
	s.tasks, s.away = tasks, away
	return err
}

func (s *Store) nextID() string { return fmt.Sprintf("TASK-%04d", len(s.tasks)+1) }

// RequestApproval creates an approval task; asking again with the same pack returns the same task.
func (s *Store) RequestApproval(caseID, role string, pack json.RawMessage, key []int, deadline string,
	preps []Preparation) (string, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	var p Pack
	if err := json.Unmarshal(pack, &p); err != nil || p.Hash == "" || len(p.Questions) != len(key) {
		return "", &Error{"bad-pack", "a pack needs a hash and one answer key per question"}
	}
	for _, t := range s.tasks {
		if t.Case == caseID && t.Target == role && t.pack.Hash == p.Hash {
			return t.ID, nil
		}
	}
	id := s.nextID()
	return id, s.append(Record{Kind: "created", Task: id, Case: caseID, TaskKind: "approval", Target: role,
		Deadline: deadline, Pack: pack, Key: key, Preparations: preps})
}

// Escalate cancels the case's open approvals and opens a task on a queue.
func (s *Store) Escalate(caseID, queue, reason string, pack json.RawMessage) (string, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	if _, ok := s.roster.Queues[queue]; !ok {
		return "", &Error{"no-queue", fmt.Sprintf("no queue %s", queue)}
	}
	for _, t := range s.sorted() {
		if t.Case == caseID && t.Kind == "approval" && t.Status == "open" {
			if err := s.append(Record{Kind: "cancelled", Task: t.ID, Reason: "the case was escalated"}); err != nil {
				return "", err
			}
		}
	}
	for _, t := range s.tasks {
		if t.Case == caseID && t.Kind == "escalation" && t.Target == queue && t.pack.Reason == reason {
			return t.ID, nil
		}
	}
	var body map[string]any
	if err := json.Unmarshal(pack, &body); err != nil {
		return "", &Error{"bad-pack", "an escalation pack must be a JSON object"}
	}
	delete(body, "hash")
	body["reason"] = reason
	body["hash"] = fmt.Sprintf("%x", sha256.Sum256(Canonical(body)))
	withHash := Canonical(body)
	id := s.nextID()
	return id, s.append(Record{Kind: "created", Task: id, Case: caseID, TaskKind: "escalation", Target: queue,
		Pack: withHash})
}

func (s *Store) sorted() []*Task {
	out := make([]*Task, 0, len(s.tasks))
	for _, t := range s.tasks {
		out = append(out, t)
	}
	sort.Slice(out, func(i, j int) bool { return out[i].ID < out[j].ID })
	return out
}

// Get returns one task.
func (s *Store) Get(id string) (Task, bool) {
	s.mu.Lock()
	defer s.mu.Unlock()
	t, ok := s.tasks[id]
	if !ok {
		return Task{}, false
	}
	return *t, true
}

// Open lists open tasks for a role or queue ("" for all).
func (s *Store) OpenTasks(target string) []Task {
	s.mu.Lock()
	defer s.mu.Unlock()
	var out []Task
	for _, t := range s.sorted() {
		if t.Status == "open" && (target == "" || t.Target == target) {
			out = append(out, *t)
		}
	}
	return out
}

func (s *Store) eligible(t *Task, person string) error {
	if t.Kind == "approval" && !slices.Contains(s.roster.People[person], t.Target) {
		return &Error{"not-eligible", fmt.Sprintf("%s does not hold the role %s", person, t.Target)}
	}
	if t.Kind == "escalation" && !slices.Contains(s.roster.Queues[t.Target].Members, person) {
		return &Error{"not-eligible", fmt.Sprintf("%s does not work the %s queue", person, t.Target)}
	}
	return nil
}

func (s *Store) task(id string) (*Task, error) {
	t, ok := s.tasks[id]
	if !ok {
		return nil, &Error{"not-found", "no task " + id}
	}
	return t, nil
}

// View records that a person opened the evidence, and returns it.
func (s *Store) View(id, person string) (json.RawMessage, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	t, err := s.task(id)
	if err == nil {
		err = s.eligible(t, person)
	}
	if err != nil {
		return nil, err
	}
	return t.Pack, s.append(Record{Kind: "viewed", Task: id, Person: person})
}

// MinimumDwell is how long a pack must be open before it can be approved.
func (s *Store) MinimumDwell(t *Task) time.Duration {
	return time.Duration(s.rules.Dwell.BaseSeconds+s.rules.Dwell.PerActionSeconds*len(t.pack.Actions)) * time.Second
}

// Outcome is the answer to an approval attempt.
type Outcome struct {
	OK      bool              `json:"ok"`
	Code    string            `json:"code,omitempty"`
	Message string            `json:"message,omitempty"`
	Tokens  map[string]string `json:"tokens,omitempty"`
}

// Approve approves if the person read the pack long enough and answered every question rightly.
func (s *Store) Approve(id, person string, answers map[string]int) (Outcome, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	t, err := s.task(id)
	if err == nil {
		err = s.eligible(t, person)
	}
	if err != nil {
		return Outcome{}, err
	}
	if t.Status != "open" {
		return Outcome{}, &Error{"closed", fmt.Sprintf("%s is %s", id, t.Status)}
	}
	refuse := func(code, message string) (Outcome, error) {
		return Outcome{Code: code, Message: message},
			s.append(Record{Kind: "refused", Task: id, Person: person, Code: code, Message: message})
	}
	mine := preparationSet(t.Preparations)
	for _, o := range s.tasks {
		if o.Case == t.Case && o.ID != t.ID && o.Status == "approved" && o.DecidedBy == person &&
			slices.Equal(preparationSet(o.Preparations), mine) {
			return refuse("twice", fmt.Sprintf("%s already approved this decision as %s", person, o.Target))
		}
	}
	opened, ok := t.Viewed[person]
	if !ok {
		return refuse("not-viewed", fmt.Sprintf("%s has not opened the evidence for %s", person, id))
	}
	at, err := time.Parse(time.RFC3339Nano, opened)
	if err != nil {
		return Outcome{}, err
	}
	dwell := s.Now().Sub(at)
	if dwell < s.MinimumDwell(t) {
		return refuse("too-fast", fmt.Sprintf("approved %.0f seconds after opening; this evidence needs at least %.0f seconds",
			dwell.Seconds(), s.MinimumDwell(t).Seconds()))
	}
	var wrong []string
	for i, q := range t.pack.Questions {
		if a, given := answers[q.ID]; !given || a != t.key[i] {
			wrong = append(wrong, q.ID)
		}
	}
	if len(wrong) > 0 {
		return refuse("attestation", fmt.Sprintf("%s answered wrongly: read what the actions do and answer again",
			joinComma(wrong)))
	}
	seconds := int(dwell.Round(time.Second).Seconds())
	if err := s.append(Record{Kind: "approved", Task: id, Person: person, DwellSeconds: &seconds}); err != nil {
		return Outcome{}, err
	}
	tokens := map[string]string{}
	for _, p := range t.Preparations {
		tokens[p.Preparation] = s.sign(t, p, person)
	}
	return Outcome{OK: true, Tokens: tokens}, nil
}

func preparationSet(ps []Preparation) []string {
	out := make([]string, 0, len(ps))
	for _, p := range ps {
		out = append(out, p.Preparation)
	}
	sort.Strings(out)
	return out
}

func joinComma(xs []string) string {
	out := ""
	for i, x := range xs {
		if i > 0 {
			out += ", "
		}
		out += x
	}
	return out
}

// Reject closes an approval with the reason the agent's owners will read.
func (s *Store) Reject(id, person, reason string) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	t, err := s.task(id)
	if err == nil {
		err = s.eligible(t, person)
	}
	if err != nil {
		return err
	}
	if len(reason) < 10 {
		return &Error{"reason-required", "a rejection needs a reason the agent's owners can act on"}
	}
	return s.append(Record{Kind: "rejected", Task: id, Person: person, Reason: reason})
}

// Claim takes an escalation; Resolve closes one the person claimed.
func (s *Store) Claim(id, person string) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	t, err := s.task(id)
	if err != nil {
		return err
	}
	if t.Kind != "escalation" || !slices.Contains(s.roster.Queues[t.Target].Members, person) {
		return &Error{"not-a-member", fmt.Sprintf("%s does not work the %s queue", person, t.Target)}
	}
	return s.append(Record{Kind: "claimed", Task: id, Person: person})
}

func (s *Store) Resolve(id, person, reason string) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	t, err := s.task(id)
	if err != nil {
		return err
	}
	if t.ClaimedBy != person {
		return &Error{"not-claimed", fmt.Sprintf("%s must be claimed by %s first", id, person)}
	}
	return s.append(Record{Kind: "resolved", Task: id, Person: person, Reason: reason})
}

// SetAway routes a person's tasks to their delegate until a time.
func (s *Store) SetAway(person string, until time.Time, delegate string) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.append(Record{Kind: "away", Person: person, Until: until.Format(time.RFC3339Nano), Delegate: delegate})
}

func (s *Store) recipients(t *Task) []string {
	var holders []string
	if t.Kind == "approval" {
		for p, roles := range s.roster.People {
			if slices.Contains(roles, t.Target) {
				holders = append(holders, p)
			}
		}
		sort.Strings(holders)
	} else {
		holders = s.roster.Queues[t.Target].Members
	}
	var out []string
	for _, p := range holders {
		if a, ok := s.away[p]; ok {
			if until, err := time.Parse(time.RFC3339Nano, a.Until); err == nil && s.Now().Before(until) {
				if slices.Contains(holders, a.Delegate) && !slices.Contains(out, a.Delegate) {
					out = append(out, a.Delegate)
				}
				continue
			}
		}
		if !slices.Contains(out, p) {
			out = append(out, p)
		}
	}
	return out
}

// Tick sends reminders before approval deadlines and pages a queue's lead for unclaimed escalations.
func (s *Store) Tick() ([]Record, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	var sent []Record
	now := s.Now()
	for _, t := range s.sorted() {
		if t.Status != "open" {
			continue
		}
		if t.Kind == "approval" && t.Deadline != "" {
			start, err1 := time.Parse(time.RFC3339Nano, t.Created)
			end, err2 := time.Parse(time.RFC3339Nano, t.Deadline)
			if err1 != nil || err2 != nil {
				return sent, errors.Join(err1, err2)
			}
			elapsed := float64(now.Sub(start)) / float64(end.Sub(start))
			for _, f := range s.rules.Reminders {
				if elapsed >= f && !slices.Contains(t.Reminders, f) {
					r := Record{Kind: "reminded", Task: t.ID, Fraction: f, To: s.recipients(t)}
					if err := s.append(r); err != nil {
						return sent, err
					}
					sent = append(sent, s.records[len(s.records)-1])
				}
			}
		}
		if t.Kind == "escalation" && !t.Paged && t.ClaimedBy == "" {
			created, err := time.Parse(time.RFC3339Nano, t.Created)
			if err != nil {
				return sent, err
			}
			if now.Sub(created) >= time.Duration(s.rules.ClaimEscalationWithinSeconds)*time.Second {
				if err := s.append(Record{Kind: "paged", Task: t.ID, To: s.roster.Queues[t.Target].Lead}); err != nil {
					return sent, err
				}
				sent = append(sent, s.records[len(s.records)-1])
			}
		}
	}
	return sent, nil
}

// sign produces the approval the gateway verifies: the same claims and HS256 encoding as the lab.
func (s *Store) sign(t *Task, p Preparation, person string) string {
	now := s.Now()
	return Sign(map[string]any{"sub": person, "role": t.Target, "aud": "capability-gateway", "case": t.Case,
		"capability": p.Capability, "preparation": p.Preparation, "params": p.ParamsHash,
		"evidence": t.pack.Hash, "iat": now.Unix(), "exp": now.Add(time.Hour).Unix()}, s.key)
}

// Canonical is the lab's canonical JSON: sorted keys, no spaces, no HTML escaping.
func Canonical(v any) []byte {
	var b bytes.Buffer
	enc := json.NewEncoder(&b)
	enc.SetEscapeHTML(false)
	_ = enc.Encode(v)
	return bytes.TrimRight(b.Bytes(), "\n")
}

// Sign encodes claims as an HS256 JSON Web Token with sorted keys, as tokens.py does.
func Sign(claims map[string]any, key []byte) string {
	enc := base64.RawURLEncoding
	sum := sha256.Sum256(key)
	kid := fmt.Sprintf("%x", sum[:8]) // the key's id, as tokens.py computes it (Chapter 19)
	header := enc.EncodeToString([]byte(`{"alg":"HS256","kid":"` + kid + `","typ":"JWT"}`))
	body, _ := json.Marshal(claims) // maps marshal with sorted keys and no spaces
	payload := header + "." + enc.EncodeToString(body)
	mac := hmac.New(sha256.New, key)
	mac.Write([]byte(payload))
	return payload + "." + enc.EncodeToString(mac.Sum(nil))
}

// Line is one approver's row in the rubber-stamp report.
type Line struct {
	Person              string   `json:"person"`
	Decisions           int      `json:"decisions"`
	ApprovalRate        float64  `json:"approvalRate"`
	MedianDwellSeconds  *float64 `json:"medianDwellSeconds"`
	AttestationFailures int      `json:"attestationFailures"`
	TooFastAttempts     int      `json:"tooFastAttempts"`
	Flags               []string `json:"flags"`
}

// Report computes approval rate, median dwell and failed questions per approver, with flags.
func Report(records []Record, rules *Rules) []Line {
	type tally struct {
		approved, rejected, attestation, tooFast int
		dwell                                    []int
	}
	people := map[string]*tally{}
	for _, r := range records {
		if r.Kind != "approved" && r.Kind != "rejected" && r.Kind != "refused" {
			continue
		}
		p := people[r.Person]
		if p == nil {
			p = &tally{}
			people[r.Person] = p
		}
		switch {
		case r.Kind == "approved":
			p.approved++
			if r.DwellSeconds != nil {
				p.dwell = append(p.dwell, *r.DwellSeconds)
			}
		case r.Kind == "rejected":
			p.rejected++
		case r.Code == "attestation":
			p.attestation++
		case r.Code == "too-fast":
			p.tooFast++
		}
	}
	names := make([]string, 0, len(people))
	for n := range people {
		names = append(names, n)
	}
	sort.Strings(names)
	f := rules.Flags
	var out []Line
	for _, n := range names {
		p := people[n]
		decisions := p.approved + p.rejected
		line := Line{Person: n, Decisions: decisions, AttestationFailures: p.attestation, TooFastAttempts: p.tooFast,
			Flags: []string{}}
		if decisions > 0 {
			line.ApprovalRate = float64(p.approved) / float64(decisions)
		}
		if len(p.dwell) > 0 {
			m := median(p.dwell)
			line.MedianDwellSeconds = &m
		}
		if decisions >= f.MinimumDecisions && line.ApprovalRate > f.ApprovalRateAbove &&
			line.MedianDwellSeconds != nil && *line.MedianDwellSeconds < f.MedianDwellBelowSeconds {
			line.Flags = append(line.Flags, fmt.Sprintf("approves %.0f%% of %d decisions in a median %.0f seconds",
				line.ApprovalRate*100, decisions, *line.MedianDwellSeconds))
		}
		if p.attestation >= f.AttestationFailuresAtLeast {
			line.Flags = append(line.Flags, fmt.Sprintf("answered %d evidence questions wrongly", p.attestation))
		}
		out = append(out, line)
	}
	return out
}

func median(xs []int) float64 {
	s := slices.Clone(xs)
	slices.Sort(s)
	n := len(s)
	if n%2 == 1 {
		return float64(s[n/2])
	}
	return float64(s[n/2-1]+s[n/2]) / 2
}
