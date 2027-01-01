"""Mock-only admission and recipient safety tests. No API calls or secrets."""
import copy
import importlib.util
from pathlib import Path
import unittest
import pathlib

spec = importlib.util.spec_from_file_location('internal', Path(__file__).with_name('testflight-internal.py'))
private = importlib.util.module_from_spec(spec)
spec.loader.exec_module(private)

OWNER = 'owner@example.invalid'
GROUP = 'owner-private'
SHA = 'a' * 40
OTHER = 'b' * 40
BUILD_ID = 'ios-build'

def group(gid=GROUP, internal=True, auto=False):
    return {'id': gid, 'attributes': {'isInternalGroup': internal,
                                     'hasAccessToAllBuilds': auto,
                                     'publicLinkEnabled': False}}

def build(audience='INTERNAL_ONLY', state='VALID', expired=False):
    return {'id': BUILD_ID, 'attributes': {'version': '27', 'buildAudienceType': audience,
                                            'processingState': state, 'expired': expired},
            'relationships': {'preReleaseVersion': {'data': {'id': 'ios-train'}}}}

def page(rows, **extra):
    return {'data': rows, 'links': {'next': None}, **extra}

class GitHubTests(unittest.TestCase):
    def setUp(self):
        self.env = {'GITHUB_EVENT_NAME': 'workflow_dispatch', 'GITHUB_REPOSITORY': private.REPO,
                    'CONFIRMATION': 'INTERNAL ONLY', 'EXPECTED_SHA': SHA,
                    'MARKETING_VERSION_INPUT': '1.1.3', 'GITHUB_SHA': SHA, 'PRIVATE_RELEASE_ENABLED':'yes',
                    'GITHUB_REF': 'refs/heads/main'}
        self.values = {
            'branches/main': {'commit': {'sha': SHA}},
            'environments/' + private.ENVIRONMENT: {'name': private.ENVIRONMENT,
                'protection_rules': [{'type': 'required_reviewers', 'reviewers': [{'type': 'User','reviewer':{'login':'superterran'}}]}],
                'deployment_branch_policy': {'protected_branches': False, 'custom_branch_policies': True}},
            'environments/' + private.ENVIRONMENT + '/deployment-branch-policies?per_page=100':
                {'total_count':1,'branch_policies':[{'name':'main','type':'branch'}]},
        }
    def get(self, path):
        return self.values[path]
    def test_exact_main_and_protection(self):
        self.assertEqual(private.verify_source(self.env, self.get), (SHA, '1.1.3'))
    def test_no_confirmation_wrong_ref_or_sha(self):
        for key,value in [('CONFIRMATION','yes'), ('GITHUB_REF','refs/heads/untrusted'),
                          ('EXPECTED_SHA',OTHER), ('GITHUB_EVENT_NAME','push'), ('PRIVATE_RELEASE_ENABLED','no')]:
            with self.subTest(key=key), self.assertRaises(RuntimeError):
                private.verify_source(dict(self.env, **{key:value}), self.get)
    def test_no_review_or_unrestricted_ref(self):
        for key,value in [('protection_rules', []), ('deployment_branch_policy', None)]:
            with self.subTest(key=key):
                values=copy.deepcopy(self.values)
                values['environments/' + private.ENVIRONMENT][key]=value
                with self.assertRaises(RuntimeError):
                    private.verify_source(self.env, values.__getitem__)
    def test_reject_broad_environment_branch_policy(self):
        self.values['environments/' + private.ENVIRONMENT + '/deployment-branch-policies?per_page=100']['branch_policies'][0]['name']='*'
        with self.assertRaises(RuntimeError):
            private.verify_source(self.env,self.get)
    def test_reject_other_environment_reviewer(self):
        self.values['environments/' + private.ENVIRONMENT]['protection_rules'][0]['reviewers'][0]['reviewer']['login']='someone-else'
        with self.assertRaises(RuntimeError):
            private.verify_source(self.env,self.get)
    def test_isolated_signer_and_keychain(self):
        env={'RUNNER_NAME':'mac-mini-transcripts'}
        home=pathlib.Path('/Users/transcripts-ci')
        private.verify_isolated_signer(env,'transcripts-ci',home,[str(home/'Library/Keychains/login.keychain-db')])
        for name,path in [('doug',str(home/'Library/Keychains/login.keychain-db')), ('transcripts-ci','/Users/doug/Library/Keychains/login.keychain-db')]:
            with self.subTest(name=name), self.assertRaises(RuntimeError):
                private.verify_isolated_signer(env,name,home,[path])
        with self.assertRaises(RuntimeError):
            private.verify_isolated_signer({'RUNNER_NAME':'harbor-mac-mini'},'transcripts-ci',home,[])
    def test_tag_is_rejected_even_when_version_matches(self):
        self.env.update(GITHUB_REF='refs/tags/v1.1.3')
        with self.assertRaises(RuntimeError):
            private.verify_source(self.env,self.get)
    def test_public_pending_blocks(self):
        def get(path):
            return {'total_count': 1 if 'status=queued' in path else 0}
        with self.assertRaises(RuntimeError):
            private.refuse_public_release_overlap(get)
    def test_idle_public_train(self):
        private.refuse_public_release_overlap(lambda _: {'total_count': 0})

class ASCTests(unittest.TestCase):
    def setUp(self):
        self.groups = [group(), group('public-beta',internal=False)]
        self.testers = {GROUP:[OWNER]}
        self.assigned = []
        self.writes = []
        self.record = build()
    def request(self,path,method='GET',data=None):
        if method!='GET':
            self.writes.append((path,method,data))
            assert path == f'betaGroups/{GROUP}/relationships/builds'
            self.assigned.append(group())
            return {}
        if path == f'apps/{private.APP}?fields[apps]=bundleId':
            return {'data':{'id':private.APP, 'attributes':{'bundleId':private.BUNDLE}}}
        if path == f'apps/{private.APP}/betaGroups?limit=200':
            return page(self.groups)
        if path.startswith('betaGroups/') and path.endswith('/betaTesters?limit=200'):
            return page([{'attributes':{'email':email}} for email in self.testers[path.split('/')[1]]])
        if path.startswith(f'builds?filter[app]={private.APP}&filter[version]=27'):
            return page([self.record], included=[{'type':'preReleaseVersions','id':'ios-train','attributes':{'platform':'IOS','version':'1.1.3'}}])
        if path == f'builds/{BUILD_ID}':
            return {'data':self.record}
        if path == f'builds/{BUILD_ID}/betaGroups?limit=200':
            return page(self.assigned)
        if path == f'builds?filter[app]={private.APP}&limit=200':
            return {'data':[{'attributes':{'version':'26'}}], 'links':{'next':'next-page'}}
        if path == 'next-page':
            return page([{'attributes':{'version':'30'}}])
        raise AssertionError(path)
    def test_owner_only_target(self):
        self.assertEqual(private.verify_group_scope(GROUP,OWNER,self.request),OWNER)
        self.assertEqual(self.writes,[])
    def test_target_must_be_internal(self):
        self.groups[0]=group(internal=False)
        with self.assertRaises(RuntimeError):
            private.verify_group_scope(GROUP,OWNER,self.request)
    def test_extra_target_member_blocks(self):
        self.testers[GROUP].append('other@example.invalid')
        with self.assertRaises(RuntimeError):
            private.verify_group_scope(GROUP,OWNER,self.request)
    def test_extra_auto_distribute_member_blocks(self):
        self.groups.append(group('other-auto',auto=True))
        self.testers['other-auto']=['other@example.invalid']
        with self.assertRaises(RuntimeError):
            private.verify_group_scope(GROUP,OWNER,self.request)
    def test_other_automatic_group_same_owner_is_allowed(self):
        self.groups.append(group('same-owner-auto',auto=True))
        self.testers['same-owner-auto']=[OWNER]
        self.assertEqual(private.verify_group_scope(GROUP,OWNER,self.request),OWNER)
    def test_next_build_reads_all_pages(self):
        self.assertEqual(private.next_build(self.request),31)
    def test_accept_only_processed_internal_ios(self):
        self.assertEqual(private.await_internal_build('27','1.1.3',self.request,wait=0),BUILD_ID)
        self.record=build(audience='APP_STORE_ELIGIBLE')
        with self.assertRaises(RuntimeError):
            private.await_internal_build('27','1.1.3',self.request,wait=0)
    def test_expired_build_blocks(self):
        self.record=build(expired=True)
        with self.assertRaises(RuntimeError):
            private.await_internal_build('27','1.1.3',self.request,wait=0)
    def test_wrong_marketing_blocks(self):
        with self.assertRaises(RuntimeError):
            private.await_internal_build('27','1.1.4',self.request,wait=0)
    def test_assignment_exact_owner_internal_group(self):
        private.assign_private(BUILD_ID,GROUP,OWNER,self.request)
        self.assertEqual(self.writes,[(f'betaGroups/{GROUP}/relationships/builds','POST',
                            {'data':[{'type':'builds','id':BUILD_ID}]})])
        private.assign_private(BUILD_ID,GROUP,OWNER,self.request)
        self.assertEqual(len(self.writes),1)
    def test_external_already_assigned_blocks_all_writes(self):
        self.assigned.append(group('public-beta',internal=False))
        with self.assertRaises(RuntimeError):
            private.assign_private(BUILD_ID,GROUP,OWNER,self.request)
        self.assertEqual(self.writes,[])
    def test_unexpected_audience_prevents_assignment(self):
        self.record=build(audience='APP_STORE_ELIGIBLE')
        with self.assertRaises(RuntimeError):
            private.assign_private(BUILD_ID,GROUP,OWNER,self.request)
        self.assertEqual(self.writes,[])

if __name__ == '__main__':
    unittest.main()
