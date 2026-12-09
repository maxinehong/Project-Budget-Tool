#!/bin/bash
# Double-click to start the Project Budget Estimator server.
cd "$(dirname "$0")"
(sleep 1.5; open "http://localhost:8000") &
python3 server.py 8000
