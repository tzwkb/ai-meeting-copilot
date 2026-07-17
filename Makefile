.PHONY: check-deployment-targets test-python test-native test validate release-locks package-service smoke-package
check-deployment-targets:
	bash scripts/validation/check-deployment-targets.sh --self-test
	bash scripts/validation/check-deployment-targets.sh --root .
	bash scripts/validation/audit-macho.sh --self-test --require-arch arm64 --max-minos 14.2
	bash scripts/validation/audit-macho.sh . --git-tracked --require-arch arm64 --max-minos 14.2
test-python:
	cd python-service && uv run pytest -q
test-native: check-deployment-targets
	swift test --package-path native/Packages/MeetingCopilotKit
test: test-python test-native
validate: check-deployment-targets
	cd python-service && uv run pytest -q
	swift test --package-path native/Packages/MeetingCopilotKit
	swift build --package-path native/Packages/MeetingCopilotKit
	uv run --project python-service python scripts/validation/run-e2e.py --config benchmarks/config/e2e.yaml --runs 1
	uv run --project python-service python scripts/contracts/sync-swift-fixtures.py --check
	cd python-service && uv run ruff check .
	cd python-service && uv run mypy src
	git diff --check
release-locks:
	uv run --project python-service python -m copilot_service.models.manifest lock-release --runtime-profile config/runtime-profile.json --baselines benchmarks/baselines --url-map packaging/artifact-distribution-urls.json --runtime-output packaging/runtime-artifacts.lock.json --model-output packaging/model-assets.lock.json --source-output packaging/bundled-sources.lock.json --repository-root .
package-service:
	bash scripts/package/build-service.sh --runtime-manifest packaging/runtime-artifacts.lock.json --source-manifest packaging/bundled-sources.lock.json
smoke-package:
	@test -n "$(APP)" || { printf 'APP is required\n' >&2; exit 2; }
	bash scripts/package/smoke-clean-machine.sh --app "$(APP)"
