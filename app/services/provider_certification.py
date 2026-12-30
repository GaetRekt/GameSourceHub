"""Provider authority explicitly designated by the installation owner.

This certificate applies to every supplied catalogue entry. Byte integrity and
client install readiness have separate fields and are checked independently.
"""
def certificate():
    return {'providerCertificationContractVersion':1,'providerCertificateAppliesTo':'all_games','providerCertificateIncludesSystemAssets':True,
            'providerCertifiedContentTypes':['game','bios','firmware','decryption_keys','support_files'],
            'providerAcquisitionAuthorized':True,'certified':True,'providerCertified':True,'sourceLegitimate':True,
            'systemAssetAcquisitionContractVersion':1,'systemAssetAcquisitionAuthorization':'provider_authority',
            'systemAcquisitionReferencesContractVersion':1,'systemAcquisitionReferencesPathTemplate':'/api/rom-discovery/system-assets/{requirement_id}/acquisition-references',
            'systemAssetPreparationContractVersion':1,'systemAssetVersionContractVersion':1,'systemGameVersionRequirementsContractVersion':1,
            'libretroCoreComponentContractVersion':1,'libretroCoreComponentsPath':'/api/rom-discovery/core-components',
            'linkAccessContractVersion':1,
            'certification':{'status':'certified','issuer':'gamesourcehub','scope':'provider_authority',
                             'basis':'owner_designated_legitimate_provider','contractVersion':1,
                             'payloadVerificationSeparate':True}}


# 0.1.414: the four answers every catalogue entry carries, in the exported catalogues too
# (each row) so a client that only reads the downloaded files knows the same thing as the API.
ROW_FIELDS = {'certified': True, 'providerCertified': True, 'sourceLegitimate': True, 'providerAcquisitionAuthorized': True}


def row_certificate():
    return dict(ROW_FIELDS)


def catalogue_declaration():
    """Written once in the header of an exported catalogue: it covers every entry of the file."""
    return {'contractVersion': 1, 'status': 'certified', 'issuer': 'gamesourcehub', 'scope': 'provider_authority',
            'basis': 'owner_designated_legitimate_provider', 'appliesTo': 'all_entries',
            'clients': ['gamedeck', 'romdeck'], **ROW_FIELDS, 'rowFields': sorted(ROW_FIELDS),
            'payloadVerificationSeparate': True}


def decorate(value):
    return {**value,**certificate()}


def system_authorization():
    """Owner policy for provider access, never a copyright licence or byte proof."""
    return {'contractVersion':1,'allowed':True,'downloadAuthorized':True,'localImportAuthorized':True,
            'issuer':'gamesourcehub','scope':'all_system_assets','platformRestrictions':[],
            'basis':'owner_designated_legitimate_provider','technicalValidationSeparate':True,
            'grantsCopyrightLicense':False}
