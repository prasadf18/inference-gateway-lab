// Command loadgen is a fixed-request-count HTTP load generator for the gateway.
//
// It sends exactly -n requests using -c concurrent connections, records the
// latency of every request, and prints throughput, latency percentiles and a
// status-code breakdown as JSON.
package main

import (
	"bytes"
	"encoding/json"
	"flag"
	"fmt"
	"io"
	"net/http"
	"os"
	"sort"
	"strings"
	"sync"
	"sync/atomic"
	"time"
)

type report struct {
	URL            string           `json:"url"`
	Requests       int64            `json:"requests"`
	Concurrency    int              `json:"concurrency"`
	DurationSec    float64          `json:"duration_seconds"`
	RequestsPerSec float64          `json:"requests_per_second"`
	StatusCounts   map[string]int64 `json:"status_counts"`
	TransportError int64            `json:"transport_errors"`
	LatencyMs      map[string]float64 `json:"latency_ms_ok"`
}

var prompts = []string{
	"translate this sentence into hindi",
	"summarise the quarterly report in three bullet points",
	"what is the weather like in pune today",
	"convert this text to speech in a calm voice",
}

func main() {
	url := flag.String("url", "http://127.0.0.1:18080", "gateway base URL")
	total := flag.Int64("n", 100000, "total number of requests to send")
	conc := flag.Int("c", 256, "concurrent connections")
	keys := flag.String("keys", "demo-key", "comma separated API keys, used round robin")
	models := flag.String("models", "small,medium,large", "comma separated models, used round robin")
	warmup := flag.Int64("warmup", 2000, "requests sent first and excluded from results")
	timeout := flag.Duration("timeout", 15*time.Second, "per-request timeout")
	flag.Parse()

	keyList := strings.Split(*keys, ",")
	modelList := strings.Split(*models, ",")

	transport := &http.Transport{
		MaxIdleConns:        *conc,
		MaxIdleConnsPerHost: *conc,
		MaxConnsPerHost:     *conc,
		IdleConnTimeout:     90 * time.Second,
	}
	client := &http.Client{Transport: transport, Timeout: *timeout}

	// Pre-build request bodies so the generator does as little work as possible.
	bodies := make([][]byte, 0, len(modelList)*len(prompts))
	for _, m := range modelList {
		for _, p := range prompts {
			b, _ := json.Marshal(map[string]string{"model": m, "prompt": p})
			bodies = append(bodies, b)
		}
	}

	send := func(i int64) (int, error) {
		req, err := http.NewRequest(http.MethodPost, *url+"/v1/infer", bytes.NewReader(bodies[int(i)%len(bodies)]))
		if err != nil {
			return 0, err
		}
		req.Header.Set("content-type", "application/json")
		req.Header.Set("x-api-key", keyList[int(i)%len(keyList)])
		resp, err := client.Do(req)
		if err != nil {
			return 0, err
		}
		io.Copy(io.Discard, resp.Body)
		resp.Body.Close()
		return resp.StatusCode, nil
	}

	runPhase := func(n int64, record bool) ([][]int32, map[int]int64, int64, time.Duration) {
		var next int64 = -1
		perWorker := make([][]int32, *conc) // latency in microseconds, successful requests only
		statusPer := make([]map[int]int64, *conc)
		var errs int64
		var wg sync.WaitGroup
		start := time.Now()
		for w := 0; w < *conc; w++ {
			statusPer[w] = map[int]int64{}
			wg.Add(1)
			go func(w int) {
				defer wg.Done()
				for {
					i := atomic.AddInt64(&next, 1)
					if i >= n {
						return
					}
					t0 := time.Now()
					code, err := send(i)
					us := int32(time.Since(t0).Microseconds())
					if err != nil {
						atomic.AddInt64(&errs, 1)
						continue
					}
					statusPer[w][code]++
					if record && code == http.StatusOK {
						perWorker[w] = append(perWorker[w], us)
					}
				}
			}(w)
		}
		wg.Wait()
		elapsed := time.Since(start)
		merged := map[int]int64{}
		for _, m := range statusPer {
			for k, v := range m {
				merged[k] += v
			}
		}
		return perWorker, merged, errs, elapsed
	}

	if *warmup > 0 {
		fmt.Fprintf(os.Stderr, "warmup: %d requests\n", *warmup)
		runPhase(*warmup, false)
	}
	fmt.Fprintf(os.Stderr, "measuring: %d requests, %d connections\n", *total, *conc)
	lat, statuses, errs, elapsed := runPhase(*total, true)

	var all []int32
	for _, l := range lat {
		all = append(all, l...)
	}
	sort.Slice(all, func(i, j int) bool { return all[i] < all[j] })
	pct := func(q float64) float64 {
		if len(all) == 0 {
			return 0
		}
		idx := int(q * float64(len(all)))
		if idx >= len(all) {
			idx = len(all) - 1
		}
		return float64(all[idx]) / 1000
	}
	var sum float64
	for _, v := range all {
		sum += float64(v)
	}
	mean := 0.0
	if len(all) > 0 {
		mean = sum / float64(len(all)) / 1000
	}

	counts := map[string]int64{}
	var done int64
	for k, v := range statuses {
		counts[fmt.Sprint(k)] = v
		done += v
	}
	out := report{
		URL:            *url,
		Requests:       done + errs,
		Concurrency:    *conc,
		DurationSec:    elapsed.Seconds(),
		RequestsPerSec: float64(done+errs) / elapsed.Seconds(),
		StatusCounts:   counts,
		TransportError: errs,
		LatencyMs: map[string]float64{
			"mean": mean, "p50": pct(0.50), "p90": pct(0.90), "p95": pct(0.95),
			"p99": pct(0.99), "p999": pct(0.999), "max": pct(1.0),
		},
	}
	enc := json.NewEncoder(os.Stdout)
	enc.SetIndent("", "  ")
	enc.Encode(out)
}
