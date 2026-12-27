---
sidebar_label: Import and export credentials
---

# How to import and export credentials

This guide shows you how to bring logins into Istota from a KeePass file, how to take all of them out as one, and how to have an encrypted copy written every day. It is about the credentials in your own Settings > Credentials. An admin's [backup of the installation](../operate/back-up-and-restore-the-configuration.md) is another file.

## Import from KeePass

Importing copies the entries. Istota never changes your file, and does not follow later changes in it.

1. In your password manager, make a group called `istota` at the top level and put the entries for the bot there. Without such a group, the preview offers the whole file.
2. Give each entry an address. Without one, the bot cannot use it.
3. Tag an entry `istota:nogrant` if it should have no access at first. **Without the tag, an entry from the `istota` group gets access in all rooms and in scheduled tasks when it is first imported.**
4. In Settings > Credentials, under Import from KeePass, choose the file. Add the key file if there is one, enter the passphrase, and choose Preview.
5. Look at the groups. New entries are selected. Changed ones are not: select one only if the file has the newer version. The preview says which stored fields stay and which are removed.
6. Choose Import selected.
7. Look at which entries got access, and take away what you do not want. The preview marks them before the import, and the result names them.

**A changed entry replaces the stored one.** The value, sites, headers and "Tasks may read the secret" are taken from the file, and a two-factor secret or custom field that the file does not have is removed. A field that is empty in the file, too large or unreadable stays as it was stored, so an empty password does not remove the stored one. With an empty address, the stored site stays too. A field that stays does not become readable by tasks through the import. The old versions go to the history, where you can restore them.

Access that you gave, narrowed or revoked stays as you set it. So does a credential you added in Istota without access. Importing a changed version can give access only to an entry that got none from an earlier import: it had no site then and was not readable by tasks, was not in the `istota` group, or had the tag `istota:nogrant`.

Entries you did not select, and credentials that are not in the file, stay as they are. A conflict is a name that belongs to another kind of credential; rename the entry in the file. For the skipped ones, the preview says why.

If the preview says that opening the file takes too much memory or time, lower the key derivation settings in your password manager, in KeePassXC under Database > Database Security > Encryption Settings, and save the file again. If it says that the file is encrypted with Twofish, choose AES or ChaCha20 in the same place and save it again. If it says that another file is being opened, try again in a moment.

Your passphrase and file are not kept.

## Export to KeePass

The file has every credential on the page in full: values, two-factor secrets, recovery codes, and passwords the bot made. Only the deployment's are left out. Whoever has the file and its password has all of them.

1. Under Export credentials, choose whether the file should also need a key file. The browser makes it. You then need the file, the password and the key file to open the export.
2. Choose the export, and confirm with the code from your mail, or your account password on an install without mail.
3. Keep the downloaded file, and the key file if you made one.
4. **Save the password before you close the dialog.** Istota shows it once and does not keep it. If you lose it, delete the file and export again.
5. Open the file in KeePassXC to see that the password works. To add the entries to a database of your own, merge the file into it.

Istota sends a mail and a notice for each export. If you get one that you did not make, somebody is using your account: change your password in Settings, which ends every session, or press "Sign out everywhere" there if you have none, then change the passwords that were in the export.

### From the machine

An operator can export and import for a user in a terminal, without a code. `/data` in these commands is `/srv/app/istota/data` on the machine. On a Mac, work inside `istota-stack shell`.

```bash
sudo istota secret export --user alice --out /data/alice.kdbx
```

The password is printed once, and no key file is used. A file that exists is refused. Move the file away from the machine, or delete it with `sudo rm /srv/app/istota/data/alice.kdbx`: it holds every credential of that user.

To import, put the file there so that the daemon's user can read it, and remove it afterwards:

```bash
sudo install -m 0600 -o 10001 -g 10001 logins.kdbx /srv/app/istota/data/logins.kdbx
sudo istota secret import --user alice /data/logins.kdbx
sudo rm /srv/app/istota/data/logins.kdbx
```

It asks for the passphrase, lists every entry, and imports all new ones without asking again. Changed ones stay as they are unless you add `--include-changed`, which replaces all of them as described above. `--keyfile` names a key file, which has to be there too.

## Get a daily backup

Istota can write an encrypted copy to your folder every day. It is encrypted so that only you can open it, not Istota or its operator. For that you make a pair of keys with [age](https://age-encryption.org) and give Istota the public one.

1. On your own computer, not on the machine that runs Istota:

   ```bash
   age-keygen -o istota-backup-key.txt
   ```

   It prints the public key, which begins with `age1`.

2. **Keep `istota-backup-key.txt` outside Istota**, for example in your password manager, and not in the folder with the backups. Istota never has it. Without it, no backup can be opened, by anybody.
3. In Settings > Credentials, under Scheduled backup, paste the public key and choose Save backup key. Confirm with the code.

The files are in `exports/credential-backups/` in your bot folder. The newest 30 are kept. If the folder is in your Nextcloud, they are copied off the machine that way; if not, copy them yourself.

**Changing the key** affects new backups only. The old files still need the old private key, so keep it as long as you keep them.

**Turn off backups** removes the key and stops new files. The old ones stay until you delete them.

### Open a backup

On the computer that has the private key:

```bash
mkdir -m 700 opened
age --decrypt -i istota-backup-key.txt istota-credentials-2026-01-15.tar.age | tar -x -C opened
```

The folder `opened` now has `credentials.kdbx`, and `PASSWORD.txt` with its password. The password lies in plain text beside the file, so delete the folder when you are done. To put the credentials back into Istota, import `credentials.kdbx` as above. This also works on a new installation: a backup does not depend on the old one's master key.

## Check that it worked

- After an import, the new credentials are in the list with a site and with access. "No site" or "No access yet" means that the bot cannot use one yet, except that "No site, only read by tasks" needs access alone.
- An export opens in KeePassXC with the password you saved.
- A day after you set up backups, there is a file with yesterday's or today's date, and you have opened one.

If a backup fails three times in a row, you get a notice.

## Related

- [KeePass files](../../reference/credentials.md#keepass-files)
- [How to back up the stack](../operate/back-up-the-stack.md)
- [How to add a credential](add-a-credential.md)
