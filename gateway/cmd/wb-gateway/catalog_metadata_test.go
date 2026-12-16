package main

import (
	"encoding/json"
	"os"
	"path/filepath"
	"reflect"
	"testing"
)

func TestReadCatalogMetadataAndReasoningEfforts(t *testing.T) {
	cat := t.TempDir()
	t.Setenv("WB_PROXY_CATALOG_DIR", cat)
	doc := map[string]any{
		"data": map[string]any{
			"models": []any{
				map[string]any{
					"id":                "deepseek-v4.1-flash",
					"name":              "DeepSeek-V4.1-Flash",
					"descriptionZh":     "中文说明",
					"descriptionEn":     "English description",
					"supportsImages":    true,
					"supportsToolCall":  true,
					"supportsReasoning": true,
					"reasoning": map[string]any{
						"supportedEfforts":   []any{"low", "high", "max"},
						"defaultEffort":      "high",
						"canDisableThinking": true,
					},
					"contextWindow": map[string]any{
						"defaultLength":    300000,
						"supportedLengths": []any{300000, 600000, 1000000},
					},
					"maxInputTokens":  1000000,
					"maxOutputTokens": 128000,
					"credits":         "x0.11",
					"vendor":          "f",
					"temperature":     1,
					"onlyReasoning":   true,
				},
			},
		},
	}
	raw, err := json.Marshal(doc)
	if err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(cat, "product-config-cn.json"), raw, 0600); err != nil {
		t.Fatal(err)
	}
	meta, source := readCatalogMetadata(t.TempDir(), "cn")
	if source == nil || source["source"] != "cache" {
		t.Fatalf("source=%v", source)
	}
	if meta["deepseek-v4.1-flash"] == nil {
		t.Fatalf("metadata missing: %v", meta)
	}
	data := catalogModelEntries([]string{"deepseek-v4.1-flash", "flash-alias"},
		map[string]string{"flash-alias": "deepseek-v4.1-flash"}, meta, "cn")
	if len(data) != 2 {
		t.Fatalf("entries=%v", data)
	}
	entry := data[0]
	if entry["id"] != "deepseek-v4.1-flash" || entry["name"] != "DeepSeek-V4.1-Flash" ||
		entry["description_zh"] != "中文说明" || entry["description_en"] != "English description" {
		t.Fatalf("identity fields=%v", entry)
	}
	if !reflect.DeepEqual(entry["reasoning_efforts"], []string{"low", "high", "max"}) ||
		entry["reasoning_default_effort"] != "high" || entry["reasoning_can_disable"] != true ||
		entry["supports_reasoning"] != true || entry["always_reasoning"] != true {
		t.Fatalf("reasoning fields=%v", entry)
	}
	if entry["context_length"] != 1000000 || entry["max_output_tokens"] != 128000 {
		t.Fatalf("limits=%v", entry)
	}
	alias := data[1]
	if alias["id"] != "flash-alias" || alias["name"] != "flash-alias" ||
		!reflect.DeepEqual(alias["reasoning_efforts"], []string{"low", "high", "max"}) {
		t.Fatalf("alias=%v", alias)
	}
}

func TestCatalogModelEntryFallback(t *testing.T) {
	entry := catalogModelEntry("unknown", nil, "cn")
	if entry["id"] != "unknown" || entry["object"] != "model" || entry["owned_by"] != "workbuddy" {
		t.Fatalf("entry=%v", entry)
	}
	if _, ok := entry["reasoning_efforts"]; ok {
		t.Fatalf("unexpected reasoning_efforts: %v", entry)
	}
}

func TestCatalogModelEntryProtocolDefaults(t *testing.T) {
	entry := catalogModelEntry("deepseek-v4.1-flash", nil, "cn")
	if !reflect.DeepEqual(entry["reasoning_efforts"], []string{"low", "high", "max"}) ||
		entry["reasoning_default_effort"] != "high" ||
		entry["supports_reasoning"] != true ||
		entry["context_length"] != 1000000 ||
		entry["max_output_tokens"] != 128000 {
		t.Fatalf("fallback entry=%v", entry)
	}
}
