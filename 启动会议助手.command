#!/bin/bash
cd "$(dirname "$0")"
ROOT="$(pwd)"
launchctl setenv AI_MEETING_COPILOT_REPOSITORY_ROOT "$ROOT"
killall MeetingCopilot 2>/dev/null
sleep 2
open "$ROOT/MeetingCopilot-Debug.app"
echo "AI_MEETING_COPILOT_REPOSITORY_ROOT=$ROOT"
echo "App launched. Close this terminal window."
