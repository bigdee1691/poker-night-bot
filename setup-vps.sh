#!/bin/bash
# Poker Night Bot — VPS Setup Script
# Run as root on a fresh Ubuntu/Debian VPS

set -e

echo "=== Poker Night Bot — VPS Setup ==="

# Update system
apt update && apt upgrade -y

# Install Python 3 + pip
apt install -y python3 python3-pip python3-venv git

# Clone or pull the repo
if [ -d "/root/poker-night-bot" ]; then
    echo "Repo exists, pulling latest..."
    cd /root/poker-night-bot && git pull
else
    echo "Cloning repo..."
    cd /root
    git clone https://github.com/bigdee1691/poker-night-bot.git
fi

cd /root/poker-night-bot

# Install dependencies
pip3 install -r requirements.txt

# Check for .env
if [ ! -f .env ]; then
    cp .env.example .env
    echo ""
    echo "!! IMPORTANT: Edit /root/poker-night-bot/.env and add your DISCORD_TOKEN !!"
    echo "   nano /root/poker-night-bot/.env"
    echo ""
fi

# Install systemd service
cp poker-bot.service /etc/systemd/system/poker-bot.service
systemctl daemon-reload
systemctl enable poker-bot
systemctl start poker-bot

echo ""
echo "=== Setup Complete! ==="
echo "Commands:"
echo "  systemctl status poker-bot    — Check status"
echo "  systemctl restart poker-bot   — Restart bot"
echo "  journalctl -u poker-bot -f    — View live logs"
echo ""
