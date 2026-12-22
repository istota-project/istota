---
sidebar_label: Record health data
---

# How to record health data

This guide shows you how to put measurements, lab results, visits, vaccinations and medications into Istota, and how to get them out again. You need no terminal.

Istota is a record and gives no medical advice. **A value without a flag does not mean that it is fine, and a flag does not mean that you are ill.** Ask a doctor.

## Know where it goes

- The values are stored on the server, and whoever runs it can read them. [Who can see what](../../reference/modules/health.md#who-can-see-it) says more.
- When you let Istota read a document, its text goes to the model provider that your install uses. A photo or a scan goes there as a whole, with your name and whatever else is on it. If you do not want that, type the values in.
- What you tell the bot, or ask it, goes there too, and stays in the history of that chat.

## Set up your profile

Open Health, then the cog at the top. Enter your date of birth, height and biological sex. The sex decides which [reference range](../../reference/modules/health.md#flags-and-ranges) a lab value is compared with, so set it before you add results. Choose the units you want to see. Save at the top.

## Log a measurement

Under Stats, choose "+ Log measurement". Pick the metric, the value and the time, and save. Or tell the bot "I weigh 82.5 kg".

**A saved measurement cannot be edited.** If one is wrong, delete it and log the right value. It is in the list under the charts, for the range that is chosen at the top: choose Delete in its menu. Or tell the bot, which can do both.

One that Garmin sent comes back with the next sync that covers its day. One from a lab report comes back when you save that report again, so correct the value in the report instead.

If you have a Garmin device, [connect it](../connect/connect-garmin.md) for sleep, steps, heart values and weight.

## Add a lab report

1. Under Labs, choose "Upload lab results", drop the PDF or picture there, and choose "Upload + extract".
2. Wait for the table. The report is beside it, or under it on a phone.
3. **Compare each row with the report.** Look at the date, the value, the unit and the decimal point. A model read them and can be wrong. Remove what is wrong, or add a row.
4. Choose "Confirm and save".

Until you confirm, it is a draft. It is under "Pending review" on the Labs page, counts nowhere, and a notification reminds you. If nothing was read, add the rows by hand or choose "Retry extraction". Results without a number, such as "negative", are left out.

To bring in many results at once, use "Import CSV" on the Labs page. ["Export CSV"](../../reference/modules/health.md#the-lab-csv) shows the form that it takes. A row that differs from a stored report of the same date and lab becomes a draft, so that you can compare.

Click a marker to see it over time. If the last value is out of range, the page explains what that can mean. That text is written by a model, for the marker and not for you.

## Add visits and conditions

Under History, choose "+ Add encounter" for a visit, or Import to have the paperwork read. You check the result before it is saved. Conditions holds your diagnoses. A condition can be linked to several visits. Do not add it again for the next visit, link it.

## Add vaccinations

Under Immunizations, choose "+ Log dose", or Import, for a picture, a PDF or a pasted list. "Paste text" is read without a model. The Coverage part says what may be due. It knows only what you entered, and [a general schedule](../../reference/modules/health.md#vaccination-coverage) that may not be your country's.

## Add medications

Under Medications, choose "+ Add". When you stop one, use Stop, which keeps it in the list with its end date. For a new dose, stop the old one and add it again with the new dose, so that you can see later what you took when. Istota does not check whether medications go together, and does not remind you.

## Keep the paperwork

A visit, condition, vaccination or medication has a place for documents: "Drop a file, or click to choose". One document can belong to several records.

- "Detach" takes it off one record. **A document that belongs to no record is deleted after 24 hours.** Attach it again before that, from the Documents page.
- "Delete" removes it from all of them at once. This cannot be undone.

## Prepare for a new doctor

Ask the bot for "a summary for my new doctor". It lists conditions, visits, vaccinations and what you take. Read it before you hand it over.

## Delete something

Each delete asks first and cannot be undone. Deleting a lab report also removes its values and its file. Deleting a visit, a condition, a vaccination or a medication keeps the documents, and the 24 hours start for those that belong to nothing else. [What stays in backups](../../reference/modules/health.md#what-deleting-removes) is in the reference.

The bot can add everything here, change all but measurements, and delete measurements, visits, conditions, vaccinations and medications, **without asking you first**. It cannot delete lab reports or documents.

## Check that it worked

A measurement is on its card under Stats, and in the list below the charts. A lab report has a column in the table under Labs. If it is missing, look under "Pending review" and check the specimen filter.

## Related

- [Health, field by field](../../reference/modules/health.md)
