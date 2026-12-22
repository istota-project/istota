---
sidebar_label: Health
---

# Health

What the health module stores, how it judges a value, and who can see it. The module is on for everyone, and each user can turn it off in Settings > Preferences, which keeps the data. The operator can turn it off for a user with `disabled_modules` in [`[users]`](../configuration/modules-and-users.md). The one setting for the operator is [`[health]`](../configuration/modules-and-users.md#health).

Istota is not a medical device and gives no medical advice. Flags compare a number with a range. Texts about a marker are general, and written by a model.

## Who can see it

| Who | What |
|---|---|
| You | Everything, on the Health pages and by asking the bot |
| The operator | Everything: the database, the uploaded files, the backups, and the transcripts of the bot's tasks. The values are not encrypted on the server's disk |
| The bot, on your own messages | Everything, in your private rooms and in shared ones. **What it answers in a shared room is read by all of its members** |
| The bot, on a message from a guest, or on a job that nobody in a shared room asked for | Nothing |
| The bot, on mail from others or by SMS | Nothing, unless you allow Health in [your settings](../../how-to/chat/let-istota-answer-people-you-dont-know.md) |
| Other users of the install | Nothing |

Uploaded files are in your bot folder, under `health/uploads/`. **Whoever can open that folder can open them**, for example in Nextcloud if you share it.

The bot is told not to write health values into its [memory](../../features/memory.md), notes, or briefings. Lasting facts, such as an allergy or a chronic condition, may go into the memory. That is an instruction and not a lock.

## What goes to the model provider

| When | What is sent |
|---|---|
| You extract a lab report, a visit or a list of vaccinations from a file | From a PDF with text, its text. From a picture or a scan, the file. Whole, with the names on it |
| You open a marker whose last value is out of range | The name of the marker, high or low, and the range. Not your value. The text is then stored, and made once for each marker and direction |
| You ask the bot, or it reads your values for a task | What it reads |

Nothing is sent when you type values in, import a CSV, paste a vaccination list, or look at the pages otherwise. The texts about vaccines come with Istota.

## Measurements

Stored in the unit shown. The pages show weight, height and temperature in the unit of your settings.

| Name | Unit | Measures | Garmin |
|---|---|---|---|
| `weight` | kg | Weight. `lb` is converted | yes |
| `resting_hr` | bpm | Resting heart rate | yes |
| `blood_pressure_systolic` | mmHg | Upper blood pressure | |
| `blood_pressure_diastolic` | mmHg | Lower blood pressure | |
| `body_fat_pct` | % | Body fat | yes |
| `body_temp` | °C | Body temperature. `°F` is converted | |
| `respiratory_rate` | brpm | Breaths in a minute | |
| `blood_oxygen` | % | Blood oxygen | |
| `sleep_duration_min` | min | Sleep | yes |
| `sleep_score` | score | Garmin's score, 0 to 100 | yes |
| `sleep_deep_min` | min | Deep sleep | yes |
| `sleep_light_min` | min | Light sleep | yes |
| `sleep_rem_min` | min | REM sleep | yes |
| `sleep_awake_min` | min | Awake at night | yes |
| `stress_avg` | score | Average stress, 0 to 100 | yes |
| `stress_max` | score | Highest stress | yes |
| `body_battery_high` | score | Highest body battery | yes |
| `body_battery_low` | score | Lowest body battery | yes |
| `steps` | steps | Steps in the day | yes |
| `active_calories` | kcal | Active calories | yes |
| `spo2_avg` | % | Average blood oxygen | yes |
| `hrv_status` | ms | Heart rate variability | yes |
| `vo2_max` | ml/kg/min | VO₂ max | yes |
| `respiration_avg` | brpm | Breaths in a minute, awake | yes |

The BMI is worked out from the last weight and your height, and not stored. Blood pressure and resting heart rate in a confirmed lab report are also entered here. A measurement cannot be changed. It can be deleted, in the list on the Stats page or by the bot. Those that came from a lab report also go with it, and come back when it is saved again.

[Garmin](../../how-to/connect/connect-garmin.md) values are added once for each day and never replaced. One that you delete is added again by a sync that covers its day. The daily sync covers the last two days, and Sync health data on the card the last seven.

## Lab reports

A report has a date of collection, a lab, a type and a specimen: `blood`, `urine`, `stool`, `saliva` or `other`. Reports from older versions have no specimen.

| Rule | |
|---|---|
| Draft | Every upload is one until you confirm it. It is on no chart |
| Same date and lab as another | The page says so and keeps both |
| Names | About 70 markers are known, with other spellings: `Hgb` is Hemoglobin. An unknown one is stored as printed, under "Other" |
| Urine | Its markers have names of their own, starting with `Urine_`, and never join the line of the one in blood |
| Results without a number | Not stored |
| Different units | The page warns, and the chart shows the numbers as they are |
| Files | PDF, or a picture. At most 25 MiB unless the operator changed it |

### Flags and ranges

| Flag | Meaning |
|---|---|
| `H` | Above the range |
| `L` | Below the range |
| `C` | Critical. Only ever taken from the report |

The range is Istota's own for the marker, for your sex where it differs. Without a sex in your settings, it is the general one. The lab's printed range is used where Istota has none, or has it in a unit that cannot be converted. So **a flag can differ from the lab's**, whose range fits its method, and your age is not considered. The lab's range is shown beside the value. A flag is worked out when a report is saved. If you change your sex in the settings later, old flags stay as they are.

A value that the bot adds from a chat has the flag that the bot gives it.

### The lab CSV

"Export CSV" gives all confirmed reports, and "Import CSV" takes this form:

```csv
,,MORPHOLOGY,LIPID PANEL
Date,Lab,Hemoglobin (g/dL),LDL (mg/dL)
,,12.0-17.5,≤100.0
2026-05-08,Example Lab,14.8,120
```

The first line and the ranges may be missing. An empty cell is no value.

| A row that | Becomes |
|---|---|
| Has the same values as any stored report, whatever its date | Nothing. It is skipped |
| Has the date and lab of a confirmed report, and other values | A draft |
| Is new | A confirmed report |

Files, notes, types and specimens are not in the CSV.

## Visits and conditions

A visit is called an encounter. A condition is `active`, `resolved` or `chronic`, may have an ICD-10 code, and can be linked to any number of visits. Unlinking keeps both, and a condition without a visit stays.

An import reads a file and shows the result for you to check. The file is kept as a document of the visits that you save.

## Vaccination coverage

19 vaccines are known, each with a kind of schedule. It is a general one, and takes no account of your age, your health or your country.

| Status | Meaning |
|---|---|
| `up_to_date` | Nothing is due within 30 days |
| `due_soon` | The next dose of a yearly or ten-yearly vaccine is due within 30 days |
| `overdue` | Its date has passed |
| `series_incomplete` | The series was started and has doses left |
| `never_recorded` | No dose is entered here. You may still have had it |
| `expired` | A vaccine for travel, whose protection has run out |
| `risk_based` | Recommended only for some people, and no dose is entered. Never shown as missing |

A finished series is `up_to_date` for good, also where a booster is usual later.

## Medications

Prescriptions, over-the-counter drugs and supplements are in one list. Each has a name, a generic name, a dose, a frequency and a route, who prescribed it and why, a start and an end. It is current until it is stopped. A stop needs no known date. The list can be asked for a time: "What was I taking in March?".

Two of the same name can be there at once, since that can be right. The bot is told to ask you about it. There is no check for interactions and no reminder.

## Documents

A document belongs to one or more records of these kinds: `encounter`, `diagnosis`, `immunization`, `medication`. The file of a lab report is separate and belongs to the report. The same file twice is stored once.

Allowed are PDF, plain text, and pictures as JPEG, PNG, HEIC, WebP or TIFF. Only you can open them on the pages, and there is no public link. The Documents page lists all of them, and "unattached" those without a record.

## What deleting removes

| You delete | Goes | Stays |
|---|---|---|
| A measurement | It | The lab report that it came from |
| A lab report | Its values, its file, and the measurements taken from it | |
| A document | The file, from every record | The records, and what was read from it |
| A visit | The visit | Its reports, conditions, medications and documents, without the link. A document without another record goes after 24 hours |
| A condition, vaccination or medication | It | Its documents, by the same rule |
| The last link of a document | After 24 hours, the document | |

Nothing of this can be undone. The database is in the daily [backups](../backups.md) for about a week more, and the operator can restore it only as a whole. **Uploaded files are in no backup of Istota.** Where the workspace is on a Nextcloud, a deleted file can be in the trash bin there. What the bot said about a value stays in the chat.

After your account is removed, the database is in the [archive](../user-removal.md) that the operator keeps.

## Used by

- [How to record health data](../../how-to/records/record-health-data.md)
- [How to connect a Garmin account](../../how-to/connect/connect-garmin.md)
