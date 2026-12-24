package tasks

import (
	"encoding/json"
	"errors"
	"net/http"
	"time"
)

// Handler serves the task service. The person acting is the authenticated subject the mesh
// passes in X-Harrowquay-Person (the human identity provider's token, checked at the edge).
//
//	POST /v1/approvals                  the workflow asks for an approval (pack, key, preparations)
//	POST /v1/escalations                the workflow escalates a case to a queue
//	GET  /v1/tasks?target=ROLE          open tasks for a role or queue
//	GET  /v1/tasks/{id}/evidence        a person opens the evidence pack (recorded)
//	POST /v1/tasks/{id}/approve         answers to the pack's questions; returns signed approvals
//	POST /v1/tasks/{id}/reject          a reason
//	POST /v1/tasks/{id}/claim           take an escalation
//	POST /v1/tasks/{id}/resolve         close a claimed escalation, with what was done
//	POST /v1/away                       until, delegate
//	GET  /v1/report                     the rubber-stamp report
func Handler(s *Store, journal string) http.Handler {
	mux := http.NewServeMux()
	person := func(r *http.Request) string { return r.Header.Get("X-Harrowquay-Person") }
	decode := func(w http.ResponseWriter, r *http.Request, v any) bool {
		if err := json.NewDecoder(http.MaxBytesReader(w, r.Body, 1<<20)).Decode(v); err != nil {
			http.Error(w, "bad request body: "+err.Error(), http.StatusBadRequest)
			return false
		}
		return true
	}
	mux.HandleFunc("POST /v1/approvals", func(w http.ResponseWriter, r *http.Request) {
		var in struct {
			Case         string          `json:"case"`
			Role         string          `json:"role"`
			Pack         json.RawMessage `json:"pack"`
			Key          []int           `json:"key"`
			Deadline     string          `json:"deadline"`
			Preparations []Preparation   `json:"preparations"`
		}
		if decode(w, r, &in) {
			id, err := s.RequestApproval(in.Case, in.Role, in.Pack, in.Key, in.Deadline, in.Preparations)
			reply(w, map[string]string{"task": id}, err)
		}
	})
	mux.HandleFunc("POST /v1/escalations", func(w http.ResponseWriter, r *http.Request) {
		var in struct {
			Case, Queue, Reason string
			Pack                json.RawMessage
		}
		if decode(w, r, &in) {
			id, err := s.Escalate(in.Case, in.Queue, in.Reason, in.Pack)
			reply(w, map[string]string{"task": id}, err)
		}
	})
	mux.HandleFunc("GET /v1/tasks", func(w http.ResponseWriter, r *http.Request) {
		reply(w, s.OpenTasks(r.URL.Query().Get("target")), nil)
	})
	mux.HandleFunc("GET /v1/tasks/{id}/evidence", func(w http.ResponseWriter, r *http.Request) {
		pack, err := s.View(r.PathValue("id"), person(r))
		reply(w, pack, err)
	})
	mux.HandleFunc("POST /v1/tasks/{id}/approve", func(w http.ResponseWriter, r *http.Request) {
		var in struct {
			Answers map[string]int `json:"answers"`
		}
		if decode(w, r, &in) {
			out, err := s.Approve(r.PathValue("id"), person(r), in.Answers)
			if err == nil && !out.OK {
				w.Header().Set("Content-Type", "application/json")
				w.WriteHeader(http.StatusUnprocessableEntity)
				_ = json.NewEncoder(w).Encode(out)
				return
			}
			reply(w, out, err)
		}
	})
	mux.HandleFunc("POST /v1/tasks/{id}/reject", func(w http.ResponseWriter, r *http.Request) {
		var in struct{ Reason string }
		if decode(w, r, &in) {
			reply(w, map[string]bool{"ok": true}, s.Reject(r.PathValue("id"), person(r), in.Reason))
		}
	})
	mux.HandleFunc("POST /v1/tasks/{id}/claim", func(w http.ResponseWriter, r *http.Request) {
		reply(w, map[string]bool{"ok": true}, s.Claim(r.PathValue("id"), person(r)))
	})
	mux.HandleFunc("POST /v1/tasks/{id}/resolve", func(w http.ResponseWriter, r *http.Request) {
		var in struct{ Reason string }
		if decode(w, r, &in) {
			reply(w, map[string]bool{"ok": true}, s.Resolve(r.PathValue("id"), person(r), in.Reason))
		}
	})
	mux.HandleFunc("POST /v1/away", func(w http.ResponseWriter, r *http.Request) {
		var in struct{ Until, Delegate string }
		if decode(w, r, &in) {
			until, err := time.Parse(time.RFC3339, in.Until)
			if err != nil {
				http.Error(w, "until must be an RFC 3339 time", http.StatusBadRequest)
				return
			}
			reply(w, map[string]bool{"ok": true}, s.SetAway(person(r), until, in.Delegate))
		}
	})
	mux.HandleFunc("GET /v1/report", func(w http.ResponseWriter, r *http.Request) {
		records, err := ReadJournal(journal)
		if err != nil {
			reply(w, nil, err)
			return
		}
		reply(w, Report(records, s.rules), nil)
	})
	return mux
}

func reply(w http.ResponseWriter, v any, err error) {
	var refusal *Error
	switch {
	case errors.As(err, &refusal) && refusal.Code == "not-found":
		http.Error(w, err.Error(), http.StatusNotFound)
	case errors.As(err, &refusal) && refusal.Code == "not-eligible":
		http.Error(w, err.Error(), http.StatusForbidden)
	case errors.As(err, &refusal):
		http.Error(w, err.Error(), http.StatusConflict)
	case err != nil:
		http.Error(w, err.Error(), http.StatusInternalServerError)
	default:
		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(v)
	}
}
