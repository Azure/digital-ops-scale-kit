// check-upgrade-path.bicep
// -------------------------------------------------------------------------------------
// Decides with upgrade-path.bicep whether aio-upgrade may change the AIO Arc
// extension from its installed version and train to the target, and fails
// before update-extensions writes anything when the change is refused. A
// version change, which is every run but a settled rerun at the installed
// version and train, also stops when the default broker runs a single backend
// replica, which cannot upgrade, and warns when the broker reports no factor.
// This step also reports the target AIO release file's notices, such as a
// deprecation, and the extension update does not report them again.
//
// It decides on the extension snapshot that resolve-aio-extension read
// through the instance's custom location, before resolve-aio reads the
// instance at the target's API version. The extension update writes that same
// extension, so a Site's `clusterName` plays no part. First it verifies, with
// upgrade-identity.bicep, that the full IDs it read are the instance's own,
// and refuses otherwise.
//
// The target is the AIO release file's, a Site override's or this step's
// parameter files', with an empty version or train kept from the installed
// extension. update-extensions applies exactly this target, chained from the
// `targetVersion` and `targetTrain` outputs, repeats the decision before it
// writes, and stops before any write when a parameter file on it would apply
// another target. Set a target override on the Site, or on this step in
// custom content, so that one target is both checked and applied.
//
// Reads nothing itself: the template declares no resources.
// -------------------------------------------------------------------------------------

import { checkDecision, preserved, upgradePaths } from 'upgrade-path.bicep'
import { identityProblem } from 'upgrade-identity.bicep'

@description('AIO extension snapshot from resolve-aio-extension.outputs.aio. Reads currentVersion, version and releaseTrain.')
param aio object

@description('Full IDs from resolve-aio-extension.outputs.identity, which must name the instance\'s own custom location, host cluster and AIO extension.')
param identity object

@description('Default broker snapshot from resolve-aio-extension.outputs.broker. Reads redundancyFactor, its backend redundancy factor.')
param broker object

@description('Target AIO version, from the Site\'s AIO release file or its `aioVersion` override. Empty keeps the installed version, as the extension update does.')
param aioVersion string = ''

@description('Target AIO release train, from the Site\'s AIO release file or its `aioTrain` override. Empty keeps the installed train.')
param aioTrain string = ''

@description('Notices from the target AIO release file, such as a deprecation, each { message: string }. Reported as warnings.')
param aioReleaseNotices array = []

var installedVersion = aio.?currentVersion ?? ''
var installedTrain = aio.?releaseTrain ?? ''
var identityRefusal = identityProblem(identity)
var decision = checkDecision(installedVersion, installedTrain, aio.?version ?? '', aioVersion, aioTrain, broker, upgradePaths)

@description('Decision: unchanged, supported or unverified. A refusal fails the deployment with the reason.')
output status string = !empty(identityRefusal)
  ? fail(identityRefusal)
  : decision.status == 'refused' ? fail(decision.message) : decision.status

@description('AIO version installed before this run, empty when the extension reports none.')
output installedVersion string = installedVersion

@description('AIO version that update-extensions applies: the target, or the installed version when the target is empty.')
output targetVersion string = preserved(aioVersion, installedVersion)

@description('AIO release train that update-extensions applies: the target, or the installed train when the target is empty.')
output targetTrain string = preserved(aioTrain, installedTrain)

@description('Warnings for Site Ops to show: an earlier change that did not complete, why the path was not checked, when it was not, and the target AIO release\'s notices.')
output warnings array = concat(decision.warnings, aioReleaseNotices)
