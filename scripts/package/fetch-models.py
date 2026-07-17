#!/usr/bin/env python3
from copilot_service.models.installer import models_main


raise SystemExit(models_main(["install", *__import__("sys").argv[1:]]))
