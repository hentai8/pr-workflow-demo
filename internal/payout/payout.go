// Package payout 把应付奖励组装成打款批次。
//
// 这是高危路径：这里的错误会直接变成打错的钱。发布摘要会单独列出对本目录的改动。
package payout

import (
	"errors"
	"sort"

	"github.com/shopspring/decimal"
)

// Item 是一笔待打款。
type Item struct {
	Address string
	Amount  decimal.Decimal
}

// Batch 是一次提交的打款集合。
type Batch struct {
	Items []Item
	Total decimal.Decimal
}

// ErrEmptyAddress 表示收款地址为空。
var ErrEmptyAddress = errors.New("payout: empty address")

// ErrNonPositiveAmount 表示金额不是正数。
var ErrNonPositiveAmount = errors.New("payout: amount must be positive")

// Build 合并同一地址的多笔应付，并按 maxItems 切成若干批次。
//
// 输出顺序按地址排序，保证同样的输入永远得到同样的批次。
func Build(items []Item, maxItems int) ([]Batch, error) {
	if maxItems <= 0 {
		return nil, errors.New("payout: maxItems must be positive")
	}
	merged := make(map[string]decimal.Decimal, len(items))
	for _, it := range items {
		if it.Address == "" {
			return nil, ErrEmptyAddress
		}
		if it.Amount.Sign() <= 0 {
			return nil, ErrNonPositiveAmount
		}
		merged[it.Address] = merged[it.Address].Add(it.Amount)
	}
	addrs := make([]string, 0, len(merged))
	for a := range merged {
		addrs = append(addrs, a)
	}
	sort.Strings(addrs)

	var batches []Batch
	for start := 0; start < len(addrs); start += maxItems {
		end := start + maxItems
		if end > len(addrs) {
			end = len(addrs)
		}
		b := Batch{Total: decimal.Zero}
		for _, a := range addrs[start:end] {
			b.Items = append(b.Items, Item{Address: a, Amount: merged[a]})
			b.Total = b.Total.Add(merged[a])
		}
		batches = append(batches, b)
	}
	return batches, nil
}

// Scale 把每笔打款按 num/den 的比例缩放，用于资金池不足额时按比例分摊。
func Scale(items []Item, num, den int64) []Item {
	out := make([]Item, len(items))
	for i, it := range items {
		ratio := decimal.NewFromInt(num).Div(decimal.NewFromInt(den))
		out[i] = Item{Address: it.Address, Amount: it.Amount.Mul(ratio)}
	}
	return out
}
