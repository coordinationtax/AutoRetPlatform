// Package ledger is the Harrowquay decision ledger: an append-only, hash-chained file of records.
//
// Each line of the file is one record:
//
//	{"seq":7,"prev":"<hash of record 6>","body":"<the entry, a JSON object, as a string>","hash":"<sha256>"}
//
// where hash = hex(sha256(prev + "\n" + body)). The body is stored as the exact string that was
// hashed, so the Python reference gateway and this service verify each other's files without
// agreeing on how to serialize JSON. Chapter 11.
package ledger

import (
	"bufio"
	"bytes"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"strings"
	"sync"
)

// Genesis is the prev of the first record.
var Genesis = strings.Repeat("0", 64)

// Record is one line of the ledger.
type Record struct {
	Seq  int64  `json:"seq"`
	Prev string `json:"prev"`
	Body string `json:"body"`
	Hash string `json:"hash"`
}

// Hash returns the hash that links a body to the record before it.
func Hash(prev, body string) string {
	sum := sha256.Sum256([]byte(prev + "\n" + body))
	return hex.EncodeToString(sum[:])
}

// ErrNotObject is returned when an entry is not a JSON object.
var ErrNotObject = errors.New("an entry must be a JSON object")

// Ledger appends records to one file. It is safe for concurrent use by one process.
type Ledger struct {
	mu   sync.Mutex
	file *os.File
	seq  int64
	head string
}

// Open opens or creates the ledger at path, verifying every record already in it.
func Open(path string) (*Ledger, error) {
	records, err := ReadFile(path)
	if err != nil && !errors.Is(err, os.ErrNotExist) {
		return nil, err
	}
	if err := Verify(records); err != nil {
		return nil, fmt.Errorf("%s does not verify: %w", path, err)
	}
	f, err := os.OpenFile(path, os.O_CREATE|os.O_APPEND|os.O_WRONLY, 0o640)
	if err != nil {
		return nil, err
	}
	l := &Ledger{file: f, head: Genesis}
	if n := len(records); n > 0 {
		l.seq, l.head = records[n-1].Seq, records[n-1].Hash
	}
	return l, nil
}

// Append adds one entry and syncs it to disk before returning.
func (l *Ledger) Append(entry []byte) (Record, error) {
	var compact bytes.Buffer
	if err := json.Compact(&compact, entry); err != nil {
		return Record{}, fmt.Errorf("an entry must be JSON: %w", err)
	}
	if compact.Len() == 0 || compact.Bytes()[0] != '{' {
		return Record{}, ErrNotObject
	}
	l.mu.Lock()
	defer l.mu.Unlock()
	body := compact.String()
	r := Record{Seq: l.seq + 1, Prev: l.head, Body: body, Hash: Hash(l.head, body)}
	line, err := json.Marshal(r)
	if err != nil {
		return Record{}, err
	}
	if _, err := l.file.Write(append(line, '\n')); err != nil {
		return Record{}, err
	}
	if err := l.file.Sync(); err != nil {
		return Record{}, err
	}
	l.seq, l.head = r.Seq, r.Hash
	return r, nil
}

// Head returns the sequence number and hash of the last record.
func (l *Ledger) Head() (int64, string) {
	l.mu.Lock()
	defer l.mu.Unlock()
	return l.seq, l.head
}

// Close closes the ledger file.
func (l *Ledger) Close() error { return l.file.Close() }

// ReadFile reads every record in a ledger file.
func ReadFile(path string) ([]Record, error) {
	f, err := os.Open(path)
	if err != nil {
		return nil, err
	}
	defer f.Close()
	var records []Record
	scanner := bufio.NewScanner(f)
	scanner.Buffer(make([]byte, 64*1024), 16*1024*1024)
	for n := 1; scanner.Scan(); n++ {
		line := bytes.TrimSpace(scanner.Bytes())
		if len(line) == 0 {
			continue
		}
		var r Record
		if err := json.Unmarshal(line, &r); err != nil {
			return nil, fmt.Errorf("line %d is not a record: %w", n, err)
		}
		records = append(records, r)
	}
	return records, scanner.Err()
}

// Verify checks that the records form one unbroken chain from the genesis hash.
func Verify(records []Record) error {
	prev := Genesis
	for i, r := range records {
		n := int64(i + 1)
		switch {
		case r.Seq != n:
			return fmt.Errorf("record %d: sequence is %d, expected %d", n, r.Seq, n)
		case r.Prev != prev:
			return fmt.Errorf("record %d: does not follow record %d", n, n-1)
		case Hash(r.Prev, r.Body) != r.Hash:
			return fmt.Errorf("record %d: hash does not match its contents", n)
		}
		prev = r.Hash
	}
	return nil
}
