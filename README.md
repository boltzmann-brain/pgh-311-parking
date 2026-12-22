# pgh-311-parking

Tired of filling in the 311 form and clicking through the same steps every time? This tool automates the process with a CLI and local one-click Web UI for reporting **illegal parking** (`ILGLPARK`) and **missed trash/recycling/bulk/yard-debris pickups** (`MSSDPICKUP`) to [Pittsburgh 311](https://pittsburghpa.my.site.com/311/s/). Designed to allow you to save preset addresses, contact information, and other default values for form fields, so that you can submit recurring reports with one click.

## Features

- **Fast Direct HTTP Mode (default)**: Calls PGH 311's Salesforce Aura / Visualforce backend endpoints directly—no Chrome, ArcGIS map iframe, or map tiles—for reports that usually complete in a few seconds.
- **Illegal Parking & Missed Pick Up**: Supports both `Illegal Parking` (`ILGLPARK`) and `Missed Pick Up` (`MSSDPICKUP` — Refuse, Recycling, Bulk, and Yard Debris/Grass/Leaves).
- **One-Click Web UI**: Launch a local web dashboard (`./report_parking.py --serve`) to submit recurring parking or missed-pickup reports with a single click, optionally attach a photo, and manage saved presets.
- **CLI Presets & Ad-Hoc Reporting**: Submit reports directly from the terminal using saved presets (`--preset`) or an address and short description.
- **Minimal Input Required**:
  - *Illegal Parking*: Only an address and short description are needed. Other mandatory questions (`Illegal Parking` type, `Unsure` for license plate, current Pittsburgh day/time, and `N/A` for vehicle/duration) are filled with sensible defaults.
  - *Missed Pick Up*: Only `--trash` (or `--missed-pickup`) and an address are needed. Defaults to `Refuse`, the current Pittsburgh weekday (`Not Sure` on weekends), `Bins`, and `No` for bins over 35 gallons, all overridable via CLI flags or presets.
- **Photo Attachments**: Supports uploading one or more photos (`-p / --photo` or via the Web UI) through PGH 311's configured upload endpoint.
- **Browser Fallback**: `--browser` preserves the original Playwright/Chrome workflow for troubleshooting or future PGH 311 frontend/API changes. `--headed` and `--screenshot` automatically imply browser mode.
- **Confirmation Extraction**: Returns the PGH 311 service request confirmation number (`26-0011xxxx`) and expected resolution date, with optional JSON output (`--json`).

## Requirements

- [uv](https://docs.astral.sh/uv/) (dependencies like `playwright` are managed automatically via inline PEP 723 script metadata)
- Google Chrome installed only if using browser fallback (`--browser`, `--headed`, or `--screenshot`)

## Quick Start

### 1. Local One-Click Web UI

Start the local web server:

```bash
./report_parking.py --serve
```

Then open **http://127.0.0.1:8311** in your browser:
- Click **Report Now** on any saved preset card to submit immediately and see the confirmation ID.
- Optionally select a photo at the top before clicking **Report Now**.
- Toggle **Dry-run mode** to resolve the address, validate GIS/service data, upload attachments, and build the request without submitting.
- Leave **Browser fallback** unchecked for the fast direct HTTP flow, or enable it to use the original Playwright/Chrome workflow.
- Add, edit, or delete recurring spots directly from the form (saved to `presets.json`).

### 2. Command Line Usage

**Submit using a saved preset:**

```bash
./report_parking.py --preset grant-sidewalk
./report_parking.py -P forbes-bikelane --photo /path/to/photo.jpg
```

**Submit an ad-hoc report with an address and description:**

```bash
./report_parking.py "414 Grant St" "Vehicle parked blocking the sidewalk"
```

**Submit with optional photo and vehicle/plate details:**

```bash
./report_parking.py "414 Grant St" "Car parked in bike lane" \
  --photo /path/to/photo.jpg \
  --plate "ABC-1234" \
  --vehicle "Silver sedan"
```

**Submit an ad-hoc missed trash / recycling / bulk / yard-debris pickup report:**

```bash
# Missed refuse/trash (defaults to Refuse, today's Pittsburgh weekday, Bins, <=35 gal)
./report_parking.py --trash "414 Grant St"

# Missed recycling with multiple containers
./report_parking.py --missed-pickup "414 Grant St" "Blue bin skipped" \
  --pickup-type Recycling --pickup-day Tuesday --container Bins,Bags --bins-over-35 No

# Missed bulk item
./report_parking.py --missed-pickup "414 Grant St" "Old couch at curb" \
  --pickup-type Bulk --bulk-item-count 1

# Missed yard debris
./report_parking.py --missed-pickup "414 Grant St" \
  --pickup-type "Yard Debris/Grass/Leaves" --pickup-day Wednesday \
  --yard-special "Yes - Fall" --yard-bagged Yes --yard-bag-count 4
```

**Test without submitting (`--dry-run`) and output JSON (`--json`):**

```bash
./report_parking.py "414 Grant St" "Vehicle blocking the sidewalk" --dry-run --json
```

**Use the slower browser fallback (for troubleshooting):**

```bash
./report_parking.py "414 Grant St" "Vehicle blocking the sidewalk" --browser --dry-run
```

### Managing Presets, Default Contact Info, & Missed-Pickup Defaults

Spot presets are stored in [`presets.json`](./presets.json), while personal presets, your contact profile (Step 4 of 5), and optional `missed_pickup_defaults` live in **`presets.local.json`** (gitignored so your address, name, email, and phone number are never committed to Git). `presets.local.json` is automatically merged on top of `presets.json`.
*(Note: On PGH 311, if you provide an email or phone number, a Last Name is required by the form—if you don't specify `--last-name`, the script automatically fills `"Resident"`).*

For missed-pickup reports, field precedence is **CLI flags > preset > `missed_pickup_defaults` > built-in defaults**. You can set any missed-pickup defaults in `presets.local.json` (e.g. `pickup_type`, `pickup_day`, `container_types`, `bins_over_35_gal`, `additional_info`, `location_details`) and override any field on a single run:

```bash
# Override pickup type or note on a saved missed-pickup preset
./report_parking.py --preset home-trash --pickup-type Refuse
./report_parking.py --preset home-trash --additional-info "Bins left out since 7am"
```

```bash
# List saved presets and default contact profile
./report_parking.py --list-presets

# Save your default email / phone (used automatically for all reports)
./report_parking.py --save-contact --email "you@example.com" --phone "412-555-1234" --first-name "Jane" --last-name "Doe"

# Clear saved contact info (revert to anonymous reporting)
./report_parking.py --clear-contact

# Save a new spot preset
./report_parking.py "900 Penn Ave" "Vehicles parked in the protected bike lane" \
  --save-preset penn-bikelane \
  --preset-label "Penn Ave Bike Lane"

# Delete a spot preset
./report_parking.py --delete-preset penn-bikelane
```

### Recurring Home-Trash Reports

Use `schedule_home_trash.sh` to run `./report_parking.py --preset home-trash` immediately and then every 24 hours until you cancel it:

```bash
# Start in the background
./schedule_home_trash.sh start

# Check whether it is running
./schedule_home_trash.sh status

# Stop the scheduler and any in-progress report
./schedule_home_trash.sh cancel
```

The scheduler keeps running after the terminal closes, but it does not restart automatically after a reboot. Failed report attempts are logged and the scheduler continues to the next 24-hour run. Logs are stored in `.home-trash-scheduler/runner.log` (gitignored). Check that the `home-trash` preset exists with `./report_parking.py --list-presets`.

## Direct HTTP Mode Notes

By default the script fetches the PGH 311 portal bootstrap, extracts the current Salesforce Aura and Visualforce remoting contexts, then calls the same backend operations used by the website:

1. `fetchAddress` resolves the typed address to Pittsburgh's canonical `address_string`, latitude/longitude, street ID, and ZIP.
2. `getgeolayers` validates the selected location against the city GIS layers.
3. `getFileUploadData` discovers the current upload endpoint and credential dynamically, then uploads optional attachments and passes their public URLs as `media_url`.
4. `createServiceRequest` submits the completed `ILGLPARK` or `MSSDPICKUP` state and returns the confirmation details.

This avoids loading the ArcGIS JavaScript API, map iframe, and map tiles. These backend calls are undocumented and can change if Pittsburgh updates the portal; use `--browser` or the Web UI's **Browser fallback** checkbox if direct mode stops working. `--dry-run` exercises address/GIS/upload/payload construction but never calls `createServiceRequest`.

## CLI Options

```text
positional arguments:
  address               Street address or intersection in Pittsburgh (or omit when using --preset / --serve).
  description           Short description (required for parking and bulk missed pick up; optional additional info for refuse/recycling/yard debris).

options:
  -h, --help            Show help message and exit.
  -P, --preset PRESET   Submit using a saved preset name from presets.json.
  --list-presets        List all saved presets and default contact info from presets.json and exit.
  --save-preset NAME    Save the provided address/description/options as a named preset in presets.json.
  --preset-label LABEL  Optional human-readable display label when using --save-preset.
  --delete-preset NAME  Delete a named preset from presets.json and exit.
  --save-contact        Save --email, --phone, --first-name, --last-name as the default contact profile in presets.local.json.
  --clear-contact       Clear the saved default contact profile in presets.local.json (revert to anonymous).
  --anonymous           Ignore any saved contact profile for this run and submit anonymously.
  --first-name NAME     Step 4 Contact: First name.
  --last-name NAME      Step 4 Contact: Last name (auto-fills 'Resident' if email/phone is set without last name).
  --email EMAIL         Step 4 Contact: Email address.
  --phone PHONE         Step 4 Contact: 10-digit US phone number (e.g. '412-555-1234').
  --presets-file PATH   Path to presets JSON file (default: ./presets.json).
  --serve               Start the local one-click Web UI server.
  --port PORT           Port for --serve Web UI (default: 8311).
  --host HOST           Host for --serve Web UI (default: 127.0.0.1).
  --service {parking,missed-pickup}
                        PGH 311 service type (default: 'parking').
  --missed-pickup, --trash
                        Shorthand for --service missed-pickup.
  --pickup-type {Refuse,Recycling,Bulk,Yard Debris/Grass/Leaves}
                        Missed Pick Up: type of missed pickup (default: 'Refuse').
  --pickup-day {Monday,Tuesday,Wednesday,Thursday,Friday,Not Sure}
                        Missed Pick Up: usual pickup day (default: current Pittsburgh weekday, or 'Not Sure' on weekends).
  --container CONTAINERS
                        Missed Pick Up (Refuse/Recycling): Bins, Bags, or Loose (repeatable or comma-separated; default: 'Bins').
  --bins-over-35 {Yes,No,Unsure}
                        Missed Pick Up (Refuse/Recycling): Are your bins larger than 35 gallons? (default: 'No').
  --bulk-on-pickup-day {Yes,No}
                        Missed Pick Up (Bulk): Was the bulk item set out on your usual pickup day? (default: 'Yes').
  --bulk-item-count {1,2,More than 2}
                        Missed Pick Up (Bulk): Number of bulk items (default: '1').
  --bulk-description TEXT
                        Missed Pick Up (Bulk): Description of bulk item(s) (defaults to positional description).
  --yard-special {Yes - Spring,Yes - Fall,No}
                        Missed Pick Up (Yard Debris): Part of Spring/Fall special pickup? (default: 'No').
  --yard-bagged {Yes,No}
                        Missed Pick Up (Yard Debris): Is yard debris bagged or bundled? (default: 'Yes').
  --yard-bag-count COUNT
                        Missed Pick Up (Yard Debris): Number of bags/bundles (default: '1').
  -p, --photo PHOTOS    Optional path to a photo/attachment to upload (can be specified multiple times).
  --report-type {Illegal Parking,Boat or Trailer Parked on Street}
                        Question 1: Type of violation (default: 'Illegal Parking').
  --day DAY             Question 3: Day of the week when issue occurs (blank or 'N/A' uses the current Pittsburgh day).
  --time TIME           Question 4: Time of day/night when issue occurs (blank or 'N/A' uses the current Pittsburgh time).
  --has-plate {Yes,No,Unsure}
                        Question 5: Does the vehicle have a license plate? (default: 'Unsure').
  --plate PLATE         License plate number (automatically sets --has-plate to 'Yes').
  --vehicle VEHICLE     Question 6: Vehicle/boat/trailer description (default: 'N/A').
  --duration DURATION   Question 7: How long the vehicle has been in place (default: 'N/A').
  --additional-info TEXT
                        Optional 'Additional Information' field on the Details step.
  --location-details TEXT
                        Optional 'Additional Information' field on the Location step.
  --dry-run             Build and validate the report without submitting it to PGH 311.
  --browser             Use the slower Playwright/Chrome workflow instead of direct HTTP.
  --headed              Run browser in visible (non-headless) mode (implies --browser).
  --screenshot PATH     Optional browser-mode screenshot path (implies --browser).
  --json                Output result as JSON.
  --quiet               Suppress progress logs on stderr.
```
