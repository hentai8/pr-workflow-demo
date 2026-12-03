package payout

import (
	"errors"
	"testing"

	"github.com/shopspring/decimal"
)

func d(s string) decimal.Decimal { return decimal.RequireFromString(s) }

func TestBuildMergesAndSplits(t *testing.T) {
	batches, err := Build([]Item{
		{"0xb", d("5")}, {"0xa", d("1")}, {"0xb", d("2")}, {"0xc", d("9")},
	}, 2)
	if err != nil {
		t.Fatal(err)
	}
	if len(batches) != 2 {
		t.Fatalf("got %d batches, want 2", len(batches))
	}
	first := batches[0]
	if first.Items[0].Address != "0xa" || first.Items[1].Address != "0xb" {
		t.Fatalf("unexpected order: %+v", first.Items)
	}
	if !first.Items[1].Amount.Equal(d("7")) || !first.Total.Equal(d("8")) {
		t.Fatalf("unexpected amounts: %+v total %s", first.Items, first.Total)
	}
	if !batches[1].Total.Equal(d("9")) {
		t.Fatalf("second batch total %s, want 9", batches[1].Total)
	}
}

func TestBuildRejectsBadInput(t *testing.T) {
	if _, err := Build([]Item{{"", d("1")}}, 10); !errors.Is(err, ErrEmptyAddress) {
		t.Fatalf("want ErrEmptyAddress, got %v", err)
	}
	if _, err := Build([]Item{{"0xa", d("0")}}, 10); !errors.Is(err, ErrNonPositiveAmount) {
		t.Fatalf("want ErrNonPositiveAmount, got %v", err)
	}
	if _, err := Build(nil, 0); err == nil {
		t.Fatal("want error for maxItems 0")
	}
}

func TestScaleHalves(t *testing.T) {
	out := Scale([]Item{{"0xa", d("10")}, {"0xb", d("4")}}, 1, 2)
	if !out[0].Amount.Equal(d("5")) || !out[1].Amount.Equal(d("2")) {
		t.Fatalf("unexpected: %+v", out)
	}
}
