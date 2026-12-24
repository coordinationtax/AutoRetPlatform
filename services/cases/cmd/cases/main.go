// Command cases runs the Harrowquay case service, or replays a journal and prints every case.
//
//	cases serve  -journal /var/lib/cases/cases.jsonl -lifecycle lifecycle.json -addr :8091
//	cases replay -lifecycle lifecycle.json build/orchestration/cases.jsonl
package main

import (
	"encoding/json"
	"flag"
	"fmt"
	"log"
	"net/http"
	"os"
	"time"

	"harrowquay.platform/services/cases"
)

func main() {
	if len(os.Args) < 2 {
		usage()
	}
	fs := flag.NewFlagSet(os.Args[1], flag.ExitOnError)
	lifecycle := fs.String("lifecycle", "platform/cases/lifecycle.json", "lifecycle file")
	journal := fs.String("journal", "cases.jsonl", "journal file")
	addr := fs.String("addr", ":8091", "listen address")
	_ = fs.Parse(os.Args[2:])
	life, err := cases.LoadLifecycle(*lifecycle)
	if err != nil {
		log.Fatal(err)
	}
	switch os.Args[1] {
	case "replay":
		if fs.NArg() != 1 {
			usage()
		}
		records, err := cases.ReadJournal(fs.Arg(0))
		if err == nil {
			var all map[string]*cases.Case
			if all, err = cases.Replay(records, life); err == nil {
				out, _ := json.MarshalIndent(all, "", "  ")
				fmt.Println(string(out))
				return
			}
		}
		fmt.Printf("FAIL  %v\n", err)
		os.Exit(1)
	case "serve":
		s, err := cases.Open(*journal, life)
		if err != nil {
			log.Fatal(err)
		}
		defer s.Close()
		srv := &http.Server{Addr: *addr, Handler: cases.Handler(s), ReadHeaderTimeout: 5 * time.Second}
		log.Printf("case service %s listening on %s", *journal, *addr)
		log.Fatal(srv.ListenAndServe())
	default:
		usage()
	}
}

func usage() {
	fmt.Fprintln(os.Stderr, "usage: cases serve [-journal F] [-lifecycle F] [-addr A] | cases replay [-lifecycle F] JOURNAL")
	os.Exit(2)
}
