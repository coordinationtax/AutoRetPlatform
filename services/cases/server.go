package cases

import (
	"encoding/json"
	"errors"
	"net/http"
)

// Handler serves the case service:
//
//	POST /v1/cases                      open a case for a triggering event
//	POST /v1/cases/{id}/transitions     move a case along its lifecycle
//	GET  /v1/cases/{id}                 one case, with its state and decision-clock stamps
func Handler(s *Store) http.Handler {
	mux := http.NewServeMux()
	mux.HandleFunc("POST /v1/cases", func(w http.ResponseWriter, r *http.Request) {
		var in struct {
			ID          string  `json:"id"`
			Decision    string  `json:"decision"`
			Requirement string  `json:"requirement"`
			Trigger     Trigger `json:"trigger"`
		}
		if err := json.NewDecoder(http.MaxBytesReader(w, r.Body, 64*1024)).Decode(&in); err != nil ||
			in.ID == "" || in.Decision == "" || in.Trigger.ID == "" {
			http.Error(w, "id, decision and trigger.id are required", http.StatusBadRequest)
			return
		}
		c, created, err := s.OpenCase(in.ID, in.Decision, in.Requirement, in.Trigger)
		if err != nil {
			http.Error(w, err.Error(), http.StatusInternalServerError)
			return
		}
		status := http.StatusOK
		if created {
			status = http.StatusCreated
		}
		writeJSON(w, status, c)
	})
	mux.HandleFunc("POST /v1/cases/{id}/transitions", func(w http.ResponseWriter, r *http.Request) {
		var in struct{ To, Outcome, Reason string }
		if err := json.NewDecoder(http.MaxBytesReader(w, r.Body, 16*1024)).Decode(&in); err != nil || in.To == "" {
			http.Error(w, "to is required", http.StatusBadRequest)
			return
		}
		c, err := s.Transition(r.PathValue("id"), in.To, in.Outcome, in.Reason)
		var refusal *Error
		switch {
		case errors.As(err, &refusal) && refusal.Code == "not-found":
			http.Error(w, err.Error(), http.StatusNotFound)
		case errors.As(err, &refusal):
			http.Error(w, err.Error(), http.StatusConflict)
		case err != nil:
			http.Error(w, err.Error(), http.StatusInternalServerError)
		default:
			writeJSON(w, http.StatusOK, c)
		}
	})
	mux.HandleFunc("GET /v1/cases/{id}", func(w http.ResponseWriter, r *http.Request) {
		c, ok := s.Get(r.PathValue("id"))
		if !ok {
			http.Error(w, "no case "+r.PathValue("id"), http.StatusNotFound)
			return
		}
		writeJSON(w, http.StatusOK, c)
	})
	return mux
}

func writeJSON(w http.ResponseWriter, status int, v any) {
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(status)
	_ = json.NewEncoder(w).Encode(v)
}
