# Security: how to report a problem

This page covers **ZX Next Remote**, **ZX Next Transfer**, their helper for the
Next's Pi (`zxunited`) and **ZX-Next-Unite**. They are made by one person, Julien
Clauzel Hi8Bytes.

## Report it privately

Use this form: <https://github.com/jclauzel/ZX-Next-Unite/security/advisories/new>

It needs a free GitHub account, and only you and the author can read the report.
Please do not put a security problem in a public issue, a comment or a video
before it is fixed.

Tell us, if you can:

* the program and its version (it is on the first screen), and the machine: the
  Next's model and core, or the PC's system;
* what you did, step by step, and what happened;
* what somebody could do with it: read files, change them, stop the program;
* whether **you know or suspect that it has already been used against someone**.
  Put that first: it is dealt with before everything else.

Leave out passwords, tokens, itch.io keys and other people's files.

## What happens next

1. You get an answer, normally within 7 days.
2. The problem is reproduced and its seriousness judged. You are told the result,
   also when it is "this is not a security problem", and why.
3. It is fixed in a new version, the most serious problems first.
4. Once the fix is out, the version's notes say what was wrong, who was
   affected and what to do. You are named there if you wish.

Please give us up to 90 days before you publish the details. If a fix needs
longer, we will tell you and agree on a date. There is no reward programme.

## Which versions get fixes

The latest version. Fixes are free for everyone who has the program: download it
again from [itch.io](https://jclauzel.itch.io/), or let ZX-Next-Unite update the
Next. ZX-Next-Unite's own versions are on its
[releases page](https://github.com/jclauzel/ZX-Next-Unite/releases).

## Known limits, by design

These programs are for **a home network you trust**. The following is known and
in the manual, so it needs no report:

* Copies between machines are not encrypted, and NextSync has no password.
* The WebDAV server has no password. It is off until you turn it on.
* ZX-Next-Unite's HTTP bridge asks for a token only if you require one in its
  Settings, and that token is not encrypted on the way.

To stay safe:

* never open ports 2048, 80 or 81 to the internet on your router;
* leave *IP Address allow list* On, as it comes;
* turn the WebDAV server on only when you need it;
* change the Pi's root password before the Pi joins a network.

**Do report** a way round one of these protections: a machine that gets in
although the allow list should stop it, a file that OS protection should have
guarded, a token that is not checked, or a download or a file name that makes the
program do something it should not.
