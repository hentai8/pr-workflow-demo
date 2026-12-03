package reward

import (
	"errors"
	"testing"

	"github.com/shopspring/decimal"
)

func d(s string) decimal.Decimal { return decimal.RequireFromString(s) }

func TestSplit(t *testing.T) {
	cases := []struct {
		name       string
		total      string
		bps        int64
		commission string
		delegator  string
	}{
		{"10 percent", "1000", 1000, "100", "900"},
		{"rounds down", "999", 1000, "99", "900"},
		{"zero commission", "1000", 0, "0", "1000"},
		{"full commission", "1000", 10000, "1000", "0"},
		{"zero total", "0", 500, "0", "0"},
		{"one unit", "1", 9999, "0", "1"},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			commission, delegator, err := Split(d(c.total), c.bps)
			if err != nil {
				t.Fatalf("unexpected error: %v", err)
			}
			if !commission.Equal(d(c.commission)) || !delegator.Equal(d(c.delegator)) {
				t.Fatalf("got (%s, %s), want (%s, %s)", commission, delegator, c.commission, c.delegator)
			}
			if !commission.Add(delegator).Equal(d(c.total)) {
				t.Fatalf("parts do not sum to total")
			}
		})
	}
}

func TestSplitRejectsBadInput(t *testing.T) {
	if _, _, err := Split(d("-1"), 100); !errors.Is(err, ErrNegativeAmount) {
		t.Fatalf("want ErrNegativeAmount, got %v", err)
	}
	for _, bps := range []int64{-1, 10001} {
		if _, _, err := Split(d("100"), bps); !errors.Is(err, ErrInvalidCommission) {
			t.Fatalf("bps %d: want ErrInvalidCommission, got %v", bps, err)
		}
	}
}

func TestAPR(t *testing.T) {
	got, err := APR(d("10"), d("73000"), 365)
	if err != nil {
		t.Fatal(err)
	}
	if !got.Equal(d("0.05")) {
		t.Fatalf("got %s, want 0.05", got)
	}
	if _, err := APR(d("10"), d("0"), 365); err == nil {
		t.Fatal("want error for zero stake")
	}
	if _, err := APR(d("-10"), d("73000"), 365); !errors.Is(err, ErrNegativeAmount) {
		t.Fatalf("want ErrNegativeAmount for a negative reward, got %v", err)
	}
}

func TestPerValidator(t *testing.T) {
	if got := PerValidator(d("100"), 3); !got.Equal(d("33")) {
		t.Fatalf("got %s, want 33", got)
	}
	if got := PerValidator(d("2"), 5); !got.Equal(d("0")) {
		t.Fatalf("got %s, want 0", got)
	}
}

func TestAverage(t *testing.T) {
	got := Average([]decimal.Decimal{d("10"), d("20"), d("31")})
	if !got.Equal(d("20")) {
		t.Fatalf("got %s, want 20", got)
	}
}
