# Content interface

Content declares the features it provides to Sites, and the Site settings it
renamed, in `contracts/content-interface.yaml` at the workspace root. A Site
that relies on a setting lists the setting's feature in `requiredFeatures`, so
content without the feature refuses the Site rather than deploying without the
setting. See [required features](site-configuration.md#required-features) for
the Site side.

```yaml
apiVersion: siteops/v1
kind: ContentInterface
features:
  - name: example.widget-control/v1
    sitePaths:
      parameters.skipAllWidgetGrants: false
      parameters.skipVaultWidgetGrant: false
deprecatedSitePaths:
  - path: parameters.skipWidgetGrant
    replacement: parameters.skipVaultWidgetGrant
```

## Features

Each feature has a content feature name: lowercase, with a dotted namespace,
ending in a version. `sitePaths` lists the Site settings that the feature adds,
each with its neutral value, which is what the setting means when a Site leaves
it out. A neutral value is a boolean, a string or an integer.

A published feature's `sitePaths` never change. Older content that provides
the same feature would otherwise admit a Site that sets a new setting, and
ignore it. A new setting goes in a new feature with its own name. Group the
settings that one capability adds into one feature, rather than one feature
for each setting. A feature that no single setting expresses lists
`sitePaths: {}`, and a Site lists it whenever it relies on the feature.

A Site that sets a listed setting must list the feature when content without
the feature would treat the Site differently. Content without the feature
leaves each listed setting at its neutral value and reads a renamed setting
under its old name, as written. So `skipAllWidgetGrants: true` needs the
feature, while `skipAllWidgetGrants: false` does not. A Site that needs the
feature and does not list it is refused with
[`content.site-feature-undeclared`](diagnostics.md#contentsite-feature-undeclared).
Each file of a Site that sets a listed setting must give it the neutral
value's type, and `null` is refused, so a file cannot silently clear a value
its parent sets. A key above a listed setting, such as `widget` for
`properties.widget.mode`, takes a mapping, or `null` to clear what earlier
files set under it. Both are
[`content.invalid-type`](diagnostics.md#contentinvalid-type), naming the file.
A parameter name with a template, in a mapping that holds or leads to a listed
or renamed setting, is refused with
[`content.site-path-templated`](diagnostics.md#contentsite-path-templated),
since the name resolves only at deployment and the checks here read the name
as written. So is a key above a renamed setting set to a template, since the
rename cannot carry a value that resolves only at deployment.

## Renamed settings

`deprecatedSitePaths` renames a Site setting. The old name keeps working with
the meaning it had, for every value, and each Site warns once for each renamed
setting it uses with
[`deprecation.site-path-renamed`](diagnostics.md#deprecationsite-path-renamed).
Sites that share the warning's text, such as Sites that inherit the old name
from one template, print it once.
Across a Site's files, the last value under either name that the merge keeps
gives the value, so a file that clears a mapping with `null` also clears an
old name that earlier files set under it.
Site Ops passes the value to templates under the new name only, and a
`{{ site.* }}` reference or a step condition that names the old name still
reads it. A label selector on `validate`, `plan` and `deploy` reads a renamed
label the same way: the new name matches whichever name a Site sets, and the
old name matches only Sites that still set it. The warning for a renamed label
says to rename it in selectors first. See
[renamed labels](targeting.md#renamed-labels).
A renamed parameter keeps working in manifest and step parameter files too.
Each such file carries the old name to the new one before the parameter tiers
merge, as a Site's files do, so the
[merge order](parameter-resolution.md#merge-order) holds whichever name each
file uses, and templates receive only the new name. That includes a name that
a manifest parameter file computes from the Site. A step parameter file
resolves its names only once the tiers merge, so when it computes the name of
a renamed parameter that another source also sets, under either name,
preparation stops with `both resolve to the same name`, as it does for any
other parameter. When two keys that still compete after the merge compute it
from the same expression, the message names that expression once and says to
keep it in one source. A parameter name that a prior step's output supplies
resolves only at deployment, so Site Ops passes it to the template as the
output gives it. Content that keeps an old parameter name in a template, so
that the rename also works for a deployment outside Site Ops, refuses a
disagreement between the two names in that template, as the shipped AIO
content's `enable-secretsync.bicep` does.
One Site file or parameter file that sets both names, as written or once its
templates resolve for a Site, is refused with
[`content.site-path-conflict`](diagnostics.md#contentsite-path-conflict).
A manifest or step parameter file that sets an old name warns once for each
old name it sets, on `validate`, `plan` and `deploy`, with
[`deprecation.parameter-path-renamed`](diagnostics.md#deprecationparameter-path-renamed).
Rename it in that file once every pipeline that reads the file uses content
with the new name, since older content reads only the old name. A parameter
file has no `requiredFeatures`, so that warning names none.
A parameter rename names one top-level parameter under each name. The content
interface refuses a nested parameter rename, such as one of
`parameters.oldBox.val`, since the parameter tiers carry a name in each file
before they merge. Renames of nested Site properties keep working.
A Site whose new name overrides a different value under the old name needs the
feature, as when a child sets `skipVaultWidgetGrant: false` over a parent's
`skipWidgetGrant: true`, since older content reads only the old name.

Keep each `deprecatedSitePaths` entry in every later release of the content.
Without it, Site Ops no longer carries a Site's value under the old name to
the new name, so the setting can silently stop applying. Deleting an entry
never retires an old name. Retiring one needs an explicit removal record, a
field that a later Site Ops adds to the content interface. With that record,
Site Ops refuses a Site that still sets the old name, and the error names the
replacement. Site Ops refuses a content interface with a field it does not
know, so an older Site Ops refuses that content rather than ignoring the
record. The content interface has no removal record yet, so every entry
stays.

## Misspelled settings

Once templates compile, `siteops plan` and `deploy` warn with
[`warning.site-path-near-miss`](diagnostics.md#warningsite-path-near-miss)
when a Site key misspells a listed or renamed setting in the same mapping,
such as `skipAllWidgetGrant`. A key that leaves out or rewords a word of the
setting does not warn, since it can mean another setting. A top level parameter warns only when no
template in the Site's plan accepts it, and only when a deployment step runs
for the Site. A key close to a renamed setting suggests the new name.

## Rules

- The fields shown above are the only ones accepted.
- A Site path names a key under `parameters` or `properties`, with at most 8
  segments, or one label under `labels`. Each segment is an identifier of at
  most 64 ASCII characters. A label's neutral value is a string.
- A path belongs to one feature, and no path contains another.
- A deprecated path is never a listed path. Its replacement is a listed path
  in the same container, and replaces only that one deprecated path.
- A deprecated path under `parameters` and its replacement each name one
  top-level parameter.
- A composed collection keeps one name. A Manifest whose composition contract
  governs a parameter that the content renames, under either name, is refused
  with `composition.invalid`.
- The document holds at most 64 features, 64 paths for each feature, 256
  listed paths and 64 deprecated paths, within 256 KiB.

## Where Site Ops reads it

Site Ops reads the document from the local workspace or from the verified
package. An absent document means the content provides no features. An
invalid document refuses `siteops validate`, `plan`, `deploy` and `inputs`
with [`content.invalid-type`](diagnostics.md#contentinvalid-type), rather than
being read as absent. The file name is exact, and a name that differs only in
case is refused. `siteops sites`, `browse` and `index` do not read it.

When a workspace has the document, the package producer checks it before any
template compiles and records the engine feature `content-interface/v1`. An
engine without that feature refuses the package, and a package that carries
the document without the feature is refused. See
[package identities](workspace-packages.md#package-identities).
