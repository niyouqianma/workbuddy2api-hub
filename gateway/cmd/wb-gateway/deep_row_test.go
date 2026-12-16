package main

import (
	"testing"
	"time"

	"workbuddy2api-hub/wb-gateway/internal/dispatch"
)

func TestDeepRowRecordsReasoningEffort(t *testing.T) {
	lease := &dispatch.Lease{
		Key:     dispatch.Key{ID: "key"},
		Account: dispatch.Account{UID: "account", Realm: "cn"},
	}
	row := deepRow("req", lease, "model", "model", "chat", "completed", 200,
		map[string]any{"prompt_tokens": float64(1)}, time.Now(), 0, false, false, "max")
	if row["reasoning_effort"] != "max" {
		t.Fatalf("reasoning_effort=%v", row["reasoning_effort"])
	}
	row = deepRow("req", lease, "model", "model", "chat", "completed", 200,
		nil, time.Now(), 0, false, false, "")
	if _, ok := row["reasoning_effort"]; ok {
		t.Fatalf("empty effort recorded: %v", row["reasoning_effort"])
	}
}
