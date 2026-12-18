package main

import (
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"slices"
	"strings"
	"sync/atomic"
	"testing"

	"workbuddy2api-hub/wb-gateway/internal/dispatch"
)

// A key restricted to the client-facing unified name must be admitted and
// forwarded with the realm's real model id (mirrors Python's original-name
// key check in wb_http_auth._key_model_error).
func TestUnifiedModelKeyAdmission(t *testing.T) {
	diskSettingsEnv(t)
	t.Setenv("WB_GO_AUTO_ROUTE", "")
	var calls atomic.Int32
	var upstreamModel atomic.Value
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		calls.Add(1)
		body, _ := io.ReadAll(r.Body)
		upstreamModel.Store(string(body))
		w.Header().Set("Content-Type", "text/event-stream")
		io.WriteString(w, "data: "+`{"choices":[{"delta":{"content":"ok"},"finish_reason":"stop"}],"usage":{"prompt_tokens":1,"completion_tokens":1,"total_tokens":2}}`+"\n\ndata: [DONE]\n\n")
	}))
	defer server.Close()

	g := newGateway(bootstrap{Token: "local", Epoch: "test", Internal: "http://127.0.0.1:1", NativeRoutes: []string{"chat"}})
	defer g.transport.CloseIdleConnections()
	defer g.upstream.CloseIdleConnections()
	g.deep = mediaEngine(t, mediaDB(t), "test")
	g.deep.standalone = true

	p := &deepPolicy{Default: "cn", Upstream: defaultUpstreamTimeouts()}
	raw := []byte(`{
		"api_keys":[{"id":"key","key":"synthetic","models":["deepseek-flash"]}],
		"default_realm":"cn",
		"unified_models_enabled":true,
		"unified_models":{"deepseek-flash":{"cn":"deepseek-v4.1-flash"}}
	}`)
	if err := diskSettings(raw, p); err != nil {
		t.Fatal(err)
	}
	p.Limit, p.WaitMS = 4, 2000
	p.Accounts = []dispatch.Account{{
		Enabled: true, UID: "cn-1", Realm: "cn", URL: server.URL,
		Models:  []string{"deepseek-v4.1-flash"},
		Headers: map[string]string{"Authorization": "Bearer mock"},
	}}
	if !g.deep.install(p) {
		t.Fatal("install failed")
	}

	req := httptest.NewRequest("POST", "/v1/chat/completions",
		strings.NewReader(`{"model":"deepseek-flash","messages":[{"role":"user","content":"hi"}]}`))
	req.Header.Set("Authorization", "Bearer synthetic")
	rec := httptest.NewRecorder()
	g.deepRequest(rec, req, "chat")
	if rec.Code != 200 {
		t.Fatalf("status %d body %s", rec.Code, rec.Body.String())
	}
	if calls.Load() != 1 {
		t.Fatalf("upstream calls = %d, want 1", calls.Load())
	}
	if body, _ := upstreamModel.Load().(string); !strings.Contains(body, `"model":"deepseek-v4.1-flash"`) {
		t.Fatalf("upstream body did not use mapped target: %s", body)
	}
}

func TestUnifiedModelKeyRoutingAndCatalog(t *testing.T) {
	diskSettingsEnv(t)
	t.Setenv("WB_GO_AUTO_ROUTE", "")
	if err := os.Unsetenv("WB_GO_AUTO_ROUTE"); err != nil {
		t.Fatal(err)
	}
	p := &deepPolicy{}
	raw := []byte(`{
		"api_keys":[{"id":"key","key":"fixture","models":["deepseek-flash"]}],
		"default_realm":"intl",
		"go_auto_route":true,
		"unified_models_enabled":true,
		"unified_models":{"deepseek-flash":{"cn":"deepseek-v4.1-flash"}}
	}`)
	if err := diskSettings(raw, p); err != nil {
		t.Fatal(err)
	}
	p.Accounts = []dispatch.Account{{
		Enabled: true, UID: "cn-1", Realm: "cn", URL: "http://127.0.0.1:1",
		Models: []string{"deepseek-v4.1-flash"},
	}}
	if got := routeCandidates(p, p.Config, "fixture", "deepseek-flash", ""); !slices.Equal(got, []string{"cn"}) {
		t.Fatalf("candidates = %v, want [cn]", got)
	}
	ids, ok := dispatch.Catalog(p.Config, "fixture", "cn", catalogAliases(p, "cn"))
	if !ok || !slices.Contains(ids, "deepseek-flash") || !slices.Contains(ids, "deepseek-v4.1-flash") {
		t.Fatalf("catalog = %v (ok=%t), want unified name and target", ids, ok)
	}
}
