package ledger

import (
	"bytes"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func open(t *testing.T) (*Ledger, string) {
	t.Helper()
	path := filepath.Join(t.TempDir(), "ledger.jsonl")
	l, err := Open(path)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { l.Close() })
	return l, path
}

func TestAppendedRecordsFormAChain(t *testing.T) {
	l, path := open(t)
	for _, e := range []string{`{"outcome":"prepared"}`, `{ "outcome" : "committed" }`, `{"outcome":"refused"}`} {
		if _, err := l.Append([]byte(e)); err != nil {
			t.Fatal(err)
		}
	}
	records, err := ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	if len(records) != 3 || records[0].Prev != Genesis || records[2].Prev != records[1].Hash {
		t.Fatalf("not a chain: %+v", records)
	}
	if records[1].Body != `{"outcome":"committed"}` {
		t.Fatalf("body not compacted: %q", records[1].Body)
	}
	if err := Verify(records); err != nil {
		t.Fatal(err)
	}
}

func TestATamperedRecordBreaksTheChain(t *testing.T) {
	l, path := open(t)
	for _, e := range []string{`{"orderValueUSD":25000}`, `{"orderValueUSD":13500}`} {
		if _, err := l.Append([]byte(e)); err != nil {
			t.Fatal(err)
		}
	}
	data, _ := os.ReadFile(path)
	os.WriteFile(path, bytes.Replace(data, []byte("25000"), []byte("2500"), 1), 0o640)
	records, _ := ReadFile(path)
	err := Verify(records)
	if err == nil || !strings.Contains(err.Error(), "record 1: hash does not match") {
		t.Fatalf("expected record 1 to fail, got %v", err)
	}
	if _, err := Open(path); err == nil {
		t.Fatal("a ledger that does not verify must not open")
	}
}

func TestARemovedRecordBreaksTheChain(t *testing.T) {
	l, path := open(t)
	for _, e := range []string{`{"n":1}`, `{"n":2}`, `{"n":3}`} {
		l.Append([]byte(e))
	}
	data, _ := os.ReadFile(path)
	lines := strings.SplitAfter(string(data), "\n")
	os.WriteFile(path, []byte(lines[0]+lines[2]), 0o640)
	records, _ := ReadFile(path)
	if err := Verify(records); err == nil || !strings.Contains(err.Error(), "record 2: sequence is 3") {
		t.Fatalf("expected a gap at record 2, got %v", err)
	}
}

func TestReopeningContinuesTheChain(t *testing.T) {
	l, path := open(t)
	l.Append([]byte(`{"n":1}`))
	l.Close()
	again, err := Open(path)
	if err != nil {
		t.Fatal(err)
	}
	defer again.Close()
	r, _ := again.Append([]byte(`{"n":2}`))
	if r.Seq != 2 {
		t.Fatalf("seq %d, want 2", r.Seq)
	}
	records, _ := ReadFile(path)
	if err := Verify(records); err != nil {
		t.Fatal(err)
	}
}

func TestOnlyJSONObjectsAreAccepted(t *testing.T) {
	l, _ := open(t)
	for _, e := range []string{`[1,2]`, `"text"`, `{not json`} {
		if _, err := l.Append([]byte(e)); err == nil {
			t.Fatalf("%s was accepted", e)
		}
	}
}

func TestTheServiceAppendsAndHasNoWayToChangeARecord(t *testing.T) {
	l, _ := open(t)
	srv := httptest.NewServer(Handler(l))
	defer srv.Close()
	resp, err := http.Post(srv.URL+"/v1/entries", "application/json", strings.NewReader(`{"outcome":"committed"}`))
	if err != nil || resp.StatusCode != http.StatusCreated {
		t.Fatalf("append: %v %v", err, resp.Status)
	}
	var rec Record
	json.NewDecoder(resp.Body).Decode(&rec)
	if rec.Seq != 1 {
		t.Fatalf("seq %d", rec.Seq)
	}
	bad, _ := http.Post(srv.URL+"/v1/entries", "application/json", strings.NewReader(`[1]`))
	if bad.StatusCode != http.StatusBadRequest {
		t.Fatalf("a non-object got %s", bad.Status)
	}
	for _, method := range []string{http.MethodPut, http.MethodDelete, http.MethodPatch} {
		req, _ := http.NewRequest(method, srv.URL+"/v1/entries", strings.NewReader(`{}`))
		resp, _ := http.DefaultClient.Do(req)
		if resp.StatusCode != http.StatusMethodNotAllowed {
			t.Fatalf("%s got %s", method, resp.Status)
		}
	}
}

// The Python reference gateway writes ledgers in the same format; this test verifies one it
// wrote, when the Python test suite has left it at HARROWQUAY_PY_LEDGER.
func TestAPythonLedgerVerifies(t *testing.T) {
	path := os.Getenv("HARROWQUAY_PY_LEDGER")
	if path == "" {
		t.Skip("HARROWQUAY_PY_LEDGER not set")
	}
	records, err := ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	if err := Verify(records); err != nil {
		t.Fatal(err)
	}
}
