# Operating notes for CI

1. Produce the archive with the real release build, not with a simplified
   test-only command.
2. Keep accidental local files and unrelated artifacts outside your release
   output directory. Pass Packgate one explicit path per invocation.
3. Use literal policy paths matching the archive. npm packages typically add
   a `package/` prefix. Python wheels generally start at the import package
   directory and also include a distribution metadata directory.
4. Run Packgate **before** credentials are handed to the publish step.
   Packgate does not need package registry credentials and never uses them.
5. Handle exit `1` as a policy failure or artifact difference, and exit `2`
   as an artifact/usage error. Do not suppress both with an unconditional
   shell success if the next stage publishes the package.
6. Keep the exact artifact bytes from the passing check. Do not rebuild
   separately in the publish stage.
7. Continue to test the installed package, verify signatures when available,
   and scan dependencies with tools appropriate to your release.
