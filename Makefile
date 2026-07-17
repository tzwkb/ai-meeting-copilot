.PHONY: check-deployment-targets test-python test-native test
check-deployment-targets:
	bash scripts/validation/check-deployment-targets.sh --self-test
	bash scripts/validation/check-deployment-targets.sh --root .
	bash scripts/validation/audit-macho.sh --self-test --require-arch arm64 --max-minos 14.2
test-python:
	cd python-service && uv run pytest -q
test-native: check-deployment-targets
	swift test --package-path native/Packages/MeetingCopilotKit
test: test-python test-native
