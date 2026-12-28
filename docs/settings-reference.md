# Local settings reference

Set these optional keys under `private_overrides` in your local profile.

- `appliance_supply_attributes`: Ordered fallback attributes for reading supply levels.
- `appliance_supply_entity_globs`: Patterns for identifying appliance supply sensors.
- `appliance_supply_label`: Optional label for appliance supply alerts.
- `appliance_temp_variance`: Allowed temperature deviation for monitored appliances.
- `appliance_temperature_entity_globs`: Patterns for identifying appliance temperature sensors.
- `appliance_temperature_label`: Optional label for appliance temperature alerts.
- `archive_legacy_option_suffix`: Local compatibility suffix for previously used archive command options.
- `back_side_cameras`: Legacy list of camera IDs using the perimeter alert policy.
- `camera_zones`: Map alert policies to lists of camera IDs.
- `critical_devices`: Device IDs that warrant higher-priority availability alerts.
- `fitness_goal_deadline`: Optional deadline shown with workout progress.
- `fitness_goal_metrics`: Goal IDs with optional labels, units and display conversions.
- `fitness_goal_name`: Optional heading for workout progress.
- `front_cameras`: Legacy list of camera IDs using the entry alert policy.
- `garage_cameras`: Legacy list of camera IDs using the quiet alert policy.
- `home_room_keywords`: Map room roles to words found in device names.
- `indoor_cameras`: Legacy list of camera IDs using the always-alert policy.
- `motion_prefix`: Entity ID prefix used to locate motion sensors.
- `newsletter_team`: Optional audience label for newsletter drafts.
- `promotion_scope_level`: Optional target level for career planning.
- `radar_chat_sources`: Chat source labels included in manual Radar runs only.

Writable Catch-up uses `enhancements.pr_manager.ai_trend_radar.enabled` in
`config/artha_config.yaml`. It considers RSS and admits Gmail newsletters to
Radar only when the exact From address matches `newsletter_senders`
(case-insensitive). This setting does not enroll senders in Gmail or change
newsletter suppression elsewhere. Catch-up does not create drafts or update
Radar State. It remembers shown ideas on this computer as hashes.
- `suppressed_cameras`: Camera IDs excluded from alerts.
- `teams_ai_channels`: Channel names included in trend monitoring.
- `temperature_entity_globs`: Patterns for identifying temperature sensors.
- `transaction_format_overrides`: Optional per-format overrides for the shipped CSV templates.
- `transaction_payment_phrases`: Phrases used to keep payments and credits out of spending totals.
- `weather_activity_keywords`: Words identifying calendar activities sensitive to weather.
