#!/usr/bin/env python3

import sys

print("Some task called an external tool it shouldn't have!", file=sys.stderr)
sys.exit(1)
