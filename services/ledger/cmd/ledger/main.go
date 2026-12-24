// Command ledger runs the Harrowquay decision ledger service or verifies a ledger file.
//
//	ledger serve  -file /var/lib/ledger/ledger.jsonl -addr :8090
//	ledger verify build/ledger.jsonl
package main

import (
	"flag"
	"fmt"
	"log"
	"net/http"
	"os"
	"time"

	"harrowquay.platform/services/ledger"
)

func main() {
	if len(os.Args) < 2 {
		usage()
	}
	switch os.Args[1] {
	case "verify":
		if len(os.Args) != 3 {
			usage()
		}
		records, err := ledger.ReadFile(os.Args[2])
		if err == nil {
			err = ledger.Verify(records)
		}
		if err != nil {
			fmt.Printf("FAIL  %v\n", err)
			os.Exit(1)
		}
		head := ledger.Genesis
		if n := len(records); n > 0 {
			head = records[n-1].Hash
		}
		fmt.Printf("ok    %d records, head %s\n", len(records), head[:12])
	case "serve":
		fs := flag.NewFlagSet("serve", flag.ExitOnError)
		file := fs.String("file", "ledger.jsonl", "ledger file")
		addr := fs.String("addr", ":8090", "listen address")
		_ = fs.Parse(os.Args[2:])
		l, err := ledger.Open(*file)
		if err != nil {
			log.Fatal(err)
		}
		defer l.Close()
		srv := &http.Server{Addr: *addr, Handler: ledger.Handler(l), ReadHeaderTimeout: 5 * time.Second}
		log.Printf("ledger %s listening on %s", *file, *addr)
		log.Fatal(srv.ListenAndServe())
	default:
		usage()
	}
}

func usage() {
	fmt.Fprintln(os.Stderr, "usage: ledger verify FILE | ledger serve [-file FILE] [-addr ADDR]")
	os.Exit(2)
}
