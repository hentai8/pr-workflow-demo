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

func TestScale(t *testing.T) {
	items := []Item{{"0xa", d("10")}, {"0xb", d("4")}, {"0xc", d("1")}}
	cases := []struct {
		name     string
		num, den int64
		want     []string // 按输入顺序，"" 表示这一笔被去掉
	}{
		{"half rounds down and drops zero", 1, 2, []string{"5", "2", ""}},
		{"two thirds rounds down", 2, 3, []string{"6", "2", ""}},
		{"full ratio keeps everything", 3, 3, []string{"10", "4", "1"}},
		{"zero ratio drops everything", 0, 5, []string{"", "", ""}},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			out, err := Scale(items, c.num, c.den)
			if err != nil {
				t.Fatalf("unexpected error: %v", err)
			}
			var want []Item
			for i, amount := range c.want {
				if amount != "" {
					want = append(want, Item{items[i].Address, d(amount)})
				}
			}
			if len(out) != len(want) {
				t.Fatalf("got %+v, want %+v", out, want)
			}
			scaledTotal, cap := decimal.Zero, decimal.Zero
			for i := range out {
				if out[i].Address != want[i].Address || !out[i].Amount.Equal(want[i].Amount) {
					t.Fatalf("got %+v, want %+v", out, want)
				}
				scaledTotal = scaledTotal.Add(out[i].Amount)
			}
			for _, it := range items {
				cap = cap.Add(it.Amount)
			}
			cap = cap.Mul(decimal.NewFromInt(c.num)).Div(decimal.NewFromInt(c.den))
			if scaledTotal.GreaterThan(cap) {
				t.Fatalf("scaled total %s exceeds the pool share %s", scaledTotal, cap)
			}
		})
	}
}

func TestScaleRejectsBadInput(t *testing.T) {
	items := []Item{{"0xa", d("10")}}
	for _, r := range [][2]int64{{1, 0}, {1, -2}, {-1, 2}, {3, 2}} {
		if _, err := Scale(items, r[0], r[1]); !errors.Is(err, ErrInvalidRatio) {
			t.Fatalf("ratio %d/%d: want ErrInvalidRatio, got %v", r[0], r[1], err)
		}
	}
	if _, err := Scale([]Item{{"0xa", d("-1")}}, 1, 2); !errors.Is(err, ErrNonPositiveAmount) {
		t.Fatalf("want ErrNonPositiveAmount, got %v", err)
	}
}
