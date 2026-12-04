# Hollandsnieuwe for Home Assistant

Unofficial Home Assistant integration for [Hollandsnieuwe](https://www.hollandsnieuwe.nl)
mobile subscriptions. Not affiliated with or endorsed by Hollandsnieuwe.

For every mobile subscription on your Mijn Hollandsnieuwe login it adds a device with:

| Sensor | Unit |
|---|---|
| Data remaining (bundle + extra allowances, per-bucket split as attribute) | MB |
| Data bundle size | MB |
| Data remaining percentage | % |
| Data used this period | MB |
| Calling minutes used this period | min |
| SMS used this period | — |
| Days until bundle refresh | d |
| Bundle refresh date | date |
| Contract end date | date |

Polls once an hour.

## Installation (HACS)

1. HACS → ⋮ → *Custom repositories* → add `https://github.com/yodax/ha-hollandsnieuwe`,
   category *Integration*.
2. Install **Hollandsnieuwe**, restart Home Assistant.
3. *Settings → Devices & services → Add integration → Hollandsnieuwe*.

## Login and the one-time code

Hollandsnieuwe asks for a one-time code (SMS or e-mail) at every login. Setup therefore
has three steps: your e-mail address and password, where to send the code, and the code.

Your **password is not stored**. The integration keeps an *offline* login token, which
stays valid as long as it is used at least once every 90 days (it is used every poll).
If it ever expires or is revoked, Home Assistant shows a *Re-authenticate* notice: enter
your password and a new code.

Don't use the same Home Assistant config entry's token anywhere else: the portal revokes
a login when an old token is reused.

## Example: low-data notification

```yaml
triggers:
  - trigger: numeric_state
    entity_id: sensor.hollandsnieuwe_robin_data_remaining_percentage
    below: 10
actions:
  - action: notify.notify
    data:
      message: "Mobile data below 10%"
```

## Privacy

Entity IDs and device names use only the first word of the subscription's name, never
your e-mail address or phone number. The integration requests only bundle, usage and
contract fields from the portal.

## License

MIT
