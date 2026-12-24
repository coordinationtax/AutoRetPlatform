package ledger

import (
	"encoding/json"
	"errors"
	"io"
	"net/http"
)

// MaxEntryBytes is the largest entry the service accepts.
const MaxEntryBytes = 256 * 1024

// Handler serves the ledger over HTTP:
//
//	POST /v1/entries   append one entry (a JSON object); returns the record
//	GET  /v1/head      the sequence number and hash of the last record
//
// There is no update and no delete. In Harrowquay only the capability gate may call
// POST, which the mesh enforces; anyone with read access may call GET.
func Handler(l *Ledger) http.Handler {
	mux := http.NewServeMux()
	mux.HandleFunc("POST /v1/entries", func(w http.ResponseWriter, r *http.Request) {
		body, err := io.ReadAll(http.MaxBytesReader(w, r.Body, MaxEntryBytes))
		if err != nil {
			http.Error(w, "entry too large or unreadable", http.StatusRequestEntityTooLarge)
			return
		}
		rec, err := l.Append(body)
		if err != nil {
			status := http.StatusInternalServerError
			var syntax *json.SyntaxError
			if errors.Is(err, ErrNotObject) || errors.As(err, &syntax) {
				status = http.StatusBadRequest
			}
			http.Error(w, err.Error(), status)
			return
		}
		writeJSON(w, http.StatusCreated, rec)
	})
	mux.HandleFunc("GET /v1/head", func(w http.ResponseWriter, r *http.Request) {
		seq, hash := l.Head()
		writeJSON(w, http.StatusOK, map[string]any{"seq": seq, "hash": hash})
	})
	return mux
}

func writeJSON(w http.ResponseWriter, status int, v any) {
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(status)
	_ = json.NewEncoder(w).Encode(v)
}
