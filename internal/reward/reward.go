// Package reward 计算质押奖励在委托人与运营方之间的分配。
package reward

import (
	"errors"

	"github.com/shopspring/decimal"
)

// BpsDenominator 是基点的分母：10000 基点 = 100%。
const BpsDenominator = 10000

// ErrInvalidCommission 表示佣金基点不在 [0, 10000] 内。
var ErrInvalidCommission = errors.New("reward: commission bps out of range")

// ErrNegativeAmount 表示奖励金额为负。
var ErrNegativeAmount = errors.New("reward: negative amount")

// Split 把一笔奖励按佣金基点拆成运营方佣金与委托人所得。
//
// 佣金向下取整到最小单位，余数全部归委托人，保证两部分之和恒等于 total。
func Split(total decimal.Decimal, commissionBps int64) (commission, delegator decimal.Decimal, err error) {
	if total.IsNegative() {
		return decimal.Zero, decimal.Zero, ErrNegativeAmount
	}
	if commissionBps < 0 || commissionBps > BpsDenominator {
		return decimal.Zero, decimal.Zero, ErrInvalidCommission
	}
	commission = total.Mul(decimal.NewFromInt(commissionBps)).
		DivRound(decimal.NewFromInt(BpsDenominator), 0).
		Truncate(0)
	if commission.GreaterThan(total) {
		commission = total
	}
	// DivRound 四舍五入，可能比向下取整多 1，这里纠正回来。
	if commission.Mul(decimal.NewFromInt(BpsDenominator)).GreaterThan(total.Mul(decimal.NewFromInt(commissionBps))) {
		commission = commission.Sub(decimal.NewFromInt(1))
	}
	return commission, total.Sub(commission), nil
}

// APR 用一个周期的奖励估算年化收益率（小数，0.05 表示 5%）。
func APR(periodReward, staked decimal.Decimal, periodsPerYear int64) (decimal.Decimal, error) {
	if staked.Sign() <= 0 {
		return decimal.Zero, errors.New("reward: staked must be positive")
	}
	if periodsPerYear <= 0 {
		return decimal.Zero, errors.New("reward: periodsPerYear must be positive")
	}
	if periodReward.IsNegative() {
		return decimal.Zero, ErrNegativeAmount
	}
	return periodReward.Mul(decimal.NewFromInt(periodsPerYear)).DivRound(staked, 8), nil
}

// PerValidator 把一个周期的奖励平均分给当前的活跃验证人，返回每个验证人的份额。
//
// 向下取整到最小单位，余数留在奖励池里，下一个周期再分。
func PerValidator(total decimal.Decimal, validators int64) decimal.Decimal {
	share, _ := total.QuoRem(decimal.NewFromInt(validators), 0)
	return share
}

// Average 返回最近若干个周期的平均奖励，用来给前端展示“近期每期收益”。
func Average(rewards []decimal.Decimal) decimal.Decimal {
	sum := decimal.Zero
	for _, r := range rewards {
		sum = sum.Add(r)
	}
	avg, _ := sum.QuoRem(decimal.NewFromInt(int64(len(rewards))), 0)
	return avg
}
