The version number is taken from the git tag of the release, so there is no version to bump in the code.

1. [Create a new release](https://github.com/Qluxzz/avanza/releases/new)
    1. Create a new tag with the name `vX.X.X` according to [semver](https://semver.org/)
    2. Release title should also be named `vX.X.X`
    3. Click the `Generate release notes` button to include a description of PRs merged since last release
    4. `Set as pre-release` should be unchecked
    5. `Set as latest release` should be checked
    6. Press `Publish release`
2. This will run the workflow [python-publish.yml](.github/workflows/python-publish.yml) which builds the package with the version from the tag and publishes it to [PyPI](https://pypi.org/project/avanza-api/).
