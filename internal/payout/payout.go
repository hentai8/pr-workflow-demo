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

// ErrInvalidRatio 表示缩放比例不合法：要求 den > 0 且 0 <= num <= den。
var ErrInvalidRatio = errors.New("payout: ratio must satisfy den > 0 and 0 <= num <= den")

// Scale 把每笔打款按 num/den 的比例缩小，用于资金池不足额时按比例分摊。
//
// 每笔向下取整到最小单位，所以缩放后的合计不会超过原合计的 num/den，
// 取整留下的零头不分配。缩放后为 0 的打款会被去掉，因为 Build 不接受 0 金额。
func Scale(items []Item, num, den int64) ([]Item, error) {
	if den <= 0 || num < 0 || num > den {
		return nil, ErrInvalidRatio
	}
	n, d := decimal.NewFromInt(num), decimal.NewFromInt(den)
	out := make([]Item, 0, len(items))
	for _, it := range items {
		if it.Amount.Sign() <= 0 {
			return nil, ErrNonPositiveAmount
		}
		// QuoRem 是精确的整数除法，不依赖全局的 DivisionPrecision。
		scaled, _ := it.Amount.Mul(n).QuoRem(d, 0)
		if scaled.Sign() > 0 {
			out = append(out, Item{Address: it.Address, Amount: scaled})
		}
	}
	return out, nil
}
