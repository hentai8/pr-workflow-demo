// Command demo 演示一次奖励拆分与打款批次的组装。
package main

import (
	"fmt"
	"log"

	"github.com/shopspring/decimal"

	"github.com/hentai8/pr-workflow-demo/internal/payout"
	"github.com/hentai8/pr-workflow-demo/internal/reward"
)

func main() {
	commission, delegator, err := reward.Split(decimal.NewFromInt(1_000_000), 800)
	if err != nil {
		log.Fatal(err)
	}
	fmt.Printf("commission=%s delegator=%s\n", commission, delegator)

	batches, err := payout.Build([]payout.Item{
		{Address: "0xoperator", Amount: commission},
		{Address: "0xdelegator", Amount: delegator},
	}, 100)
	if err != nil {
		log.Fatal(err)
	}
	for i, b := range batches {
		fmt.Printf("batch %d: %d items, total %s\n", i, len(b.Items), b.Total)
	}
}
