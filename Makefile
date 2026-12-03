.PHONY: test build fmt

test: ## 单元测试（CI 跑的就是这一条）
	go test -race -count=1 ./...

build: ## 编译全部包
	go build ./...

fmt: ## 格式化
	gofmt -l -w .
