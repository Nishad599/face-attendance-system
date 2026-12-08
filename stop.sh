#!/bin/bash
cd "$(dirname "$0")"

# When the systemd unit owns the app, hand over: a pkill here is undone by
# Restart=always five seconds later, and a nohup copy then fights it for the port.
if systemctl is-enabled --quiet attendance 2>/dev/null; then
    exec sudo -n systemctl stop attendance
fi

# Stop using PID file
if [ -f app.pid ]; then
    kill $(cat app.pid)
    rm app.pid
    echo "🛑 Application stopped."
else
    echo "⚠ No PID file. Stopping all running instances..."
    pkill -f main_with_face_recognition.py
    echo "🛑 Application stopped."
fi
