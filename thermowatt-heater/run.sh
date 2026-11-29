#!/usr/bin/with-contenv bashio
set -e


EMAIL=$(bashio::config 'email')
PASSWORD=$(bashio::config 'password')
export POLL_INTERVAL
POLL_INTERVAL=$(bashio::config 'poll_interval' 300)
export HEATING_POLL_INTERVAL
HEATING_POLL_INTERVAL=$(bashio::config 'heating_poll_interval' 180)
export DAILY_BUDGET
DAILY_BUDGET=$(bashio::config 'daily_budget' 250)
export GRID_POWER_ENTITY
GRID_POWER_ENTITY=$(bashio::config 'grid_power_entity' 'sensor.grid_power')
export GRID_RATE
GRID_RATE=$(bashio::config 'grid_rate' 0)

export MQTT_HOST
export MQTT_PORT
export MQTT_USER
export MQTT_PASSWORD

MQTT_HOST="$(bashio::services mqtt "host")"
MQTT_PORT="$(bashio::services mqtt "port")"
MQTT_USER="$(bashio::services mqtt "username")"
MQTT_PASSWORD="$(bashio::services mqtt "password")"

bashio::log.info "Starting Thermowatt Bridge for $EMAIL..."

python3 -u /thermowatt_bridge.py "$EMAIL" "$PASSWORD"
