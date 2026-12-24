// Command tasks runs the Harrowquay human task service, or replays a journal and reports on it.
//
//	tasks serve  -journal /var/lib/tasks/tasks.jsonl -addr :8093   (signing key in HARROWQUAY_TASKS_KEY)
//	tasks replay build/orchestration/tasks.jsonl
//	tasks report build/orchestration/tasks.jsonl
package main

import (
	"encoding/json"
	"flag"
	"fmt"
	"log"
	"net/http"
	"os"
	"time"

	"harrowquay.platform/services/tasks"
)

func main() {
	if len(os.Args) < 2 {
		usage()
	}
	fs := flag.NewFlagSet(os.Args[1], flag.ExitOnError)
	rulesPath := fs.String("rules", "platform/tasks/rules.json", "rules file")
	rosterPath := fs.String("roster", "platform/tasks/roster.json", "roster file")
	journal := fs.String("journal", "tasks.jsonl", "journal file")
	addr := fs.String("addr", ":8093", "listen address")
	_ = fs.Parse(os.Args[2:])
	rules, err := tasks.LoadRules(*rulesPath)
	if err != nil {
		log.Fatal(err)
	}
	switch os.Args[1] {
	case "replay", "report":
		if fs.NArg() != 1 {
			usage()
		}
		records, err := tasks.ReadJournal(fs.Arg(0))
		if err != nil {
			fmt.Printf("FAIL  %v\n", err)
			os.Exit(1)
		}
		var out any
		if os.Args[1] == "report" {
			out = tasks.Report(records, rules)
		} else if all, _, err := tasks.Replay(records); err != nil {
			fmt.Printf("FAIL  %v\n", err)
			os.Exit(1)
		} else {
			out = all
		}
		b, _ := json.MarshalIndent(out, "", "  ")
		fmt.Println(string(b))
	case "serve":
		roster, err := tasks.LoadRoster(*rosterPath)
		if err != nil {
			log.Fatal(err)
		}
		key := os.Getenv("HARROWQUAY_TASKS_KEY")
		if key == "" {
			log.Fatal("HARROWQUAY_TASKS_KEY is not set (in the cluster it is mounted from OpenBao)")
		}
		s, err := tasks.Open(*journal, rules, roster, []byte(key))
		if err != nil {
			log.Fatal(err)
		}
		defer s.Close()
		go func() {
			for range time.Tick(30 * time.Second) {
				if _, err := s.Tick(); err != nil {
					log.Printf("tick: %v", err)
				}
			}
		}()
		srv := &http.Server{Addr: *addr, Handler: tasks.Handler(s, *journal), ReadHeaderTimeout: 5 * time.Second}
		log.Printf("task service %s listening on %s", *journal, *addr)
		log.Fatal(srv.ListenAndServe())
	default:
		usage()
	}
}

func usage() {
	fmt.Fprintln(os.Stderr, "usage: tasks serve [-journal F] [-rules F] [-roster F] [-addr A] | tasks replay|report [-rules F] JOURNAL")
	os.Exit(2)
}
