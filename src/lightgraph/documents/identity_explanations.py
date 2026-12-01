"""Source-bound identity interpretations of ordinary, versioned business text."""
import re

from pydantic import Field

from lightgraph.contracts import StrictModel, digest


class IdentityExplanation(StrictModel):
    evidence_ref: str = Field(min_length=1, max_length=512)
    quote: str = Field(min_length=1, max_length=8000,
        description='An exact, continuous quotation from the fully read applicable document section.')
    source_id: str = Field(min_length=1)
    schema_name: str = Field(default='public', alias='schema')
    table: str = Field(min_length=1)
    key_columns: list[str] = Field(min_length=1, max_length=32)
    key_roles: list[str] = Field(min_length=1, max_length=32,
        description='Ordered semantic key roles explicitly named in the quotation, including every identity qualifier.')
    version: str | None = Field(default=None, min_length=1, max_length=200,
        description='The identifier-system edition stated in the text, if any; not the document file revision.')


_LOCAL = re.compile(
    r'(?:各自|独立|本地|自管|自行|单独|分别.{0,8}(?:独立|自管|自行|编制|维护|分配|管理)).{0,18}(?:编号|编码|标识|号码)|'
    r'(?:编号|编码|标识|号码).{0,18}(?:各自|独立|本地|自管|自行|单独)|'
    r'仅在.{0,24}唯一|(?:不(?!同(?:系统|来源|表|数据源|数据表))|不能|不可|并非|无法).{0,12}(?:同一|相同|共享|合并|唯一)|'
    r'\b(?:independent|local|own)\s+(?:identifiers?|codes?|numbers?|numbering)\b|'
    r'\b(?:not|never)\b.{0,32}\b(?:same|shared|share|unique)\b', re.I)
_SHARED = re.compile(
    r'(?:全局|跨表|跨来源|跨系统|全企业|全集团|全公司|所有系统|各系统).{0,24}(?:唯一|同一|相同)|'
    r'(?:统一|共同|共享).{0,24}(?:唯一|同一对象|同一实体)|'
    r'(?:同码|相同编码|相同编号|相同标识).{0,12}(?:表示|代表|指向|对应|标识)同一|'
    r'\bglobally\s+unique\b|\bunique\s+across\b|'
    r'\b(?:same|matching)\s+(?:codes?|identifiers?)\b.{0,40}\b(?:same|one)\b', re.I)
_VERSION = re.compile(r'版本|版次|\b(?:version|edition|revision)\b', re.I)
_STATED_VERSION_RE = re.compile(
    r'(?:版本|版次|\b(?:version|edition|revision)\b)\s*(?:号|为|是|:|：|=|\bis\b)?\s*'
    r'[「『"“\'`]?([A-Za-z0-9][A-Za-z0-9_.\-]*(?:\s+\d+[A-Za-z0-9_.\-]*)?|'
    r'第[一二三四五六七八九十\d]+(?:版|期)|[一二三四五六七八九十]+(?:版|期))[」』"”\'`]?',
    re.I,
)


def _version_verified(quote: str, proposed_version: str | None) -> bool:
    """Verify that proposed_version matches the complete version token(s) stated in quote."""
    stated = {
        ' '.join(m.group(1).strip().split()).casefold()
        for m in _STATED_VERSION_RE.finditer(quote)
        if m.group(1).strip()
    }
    has_version_keyword = bool(_VERSION.search(quote))
    if not proposed_version:
        return not has_version_keyword and not stated
    norm_ver = ' '.join(proposed_version.strip().split())
    if not norm_ver:
        return False
    # Never accept a partial prefix/substring of an alphanumeric/dotted/hyphenated identifier (e.g. 'v' for 'v1').
    token_pattern = r'(?<![A-Za-z0-9_.\-])' + re.escape(norm_ver) + r'(?![A-Za-z0-9_.\-])'
    if not re.search(token_pattern, quote):
        return False
    if len(stated) > 1:
        return False
    if len(stated) == 1:
        return norm_ver.casefold() in stated
    return True
_SHARED_SYSTEM = re.compile(
    r'(?:跨表|跨来源|跨系统|各系统|所有系统|不同来源|不同系统|全集团|全企业|全公司).{0,24}'
    r'(?:共享|共用|统一|同一).{0,24}(?:编号体系|编码体系|标识体系|编号|编码|标识)|'
    r'(?:共享|共用|统一|同一).{0,24}(?:编号体系|编码体系|标识体系).{0,24}'
    r'(?:跨表|跨来源|跨系统|各系统|所有系统|不同来源|不同系统|全集团|全企业|全公司)|'
    r'\b(?:all|across)\s+(?:source\s+)?systems\b.{0,40}\b(?:shared|common|same)\b.{0,24}'
    r'\b(?:identifier|numbering|code)\s+(?:system|namespace)\b', re.I)
_QUALIFIED = re.compile(
    r'除.{0,30}外|但是.{0,28}(?:仅|只|不|非|未|待|限|除|各自|独立|本地|例外|条件|前提)|仅在|只在|限于|'
    r'前提条件|唯一.{0,12}(?:前提|条件)|(?:前提|条件).{0,12}(?:唯一|同一|相同)|在.{0,12}条件下.{0,12}(?:唯一|有效)|'
    r'例外|可能|通常|尚未|尚不|未(?:确认|验证|核实|保证|确保|证明|统一|实现)|待(?:确认|验证|核实)|'
    r'是否.{0,18}(?:唯一|同一|相同|共享|一致|通用|跨|统一)|不清楚|不确定|'
    r'目标|要求(?!.{0,4}(?:遵循|采用|使用|执行|按照|符合))|期望|预计|计划|'
    r'需要.{0,20}(?:区分|共同确定|联合唯一)|'
    r'(?:应当|应该|需要|必须)(?!非空|必填|填写|录入|.{0,4}(?:遵循|采用|使用|执行|按照|符合))|'
    r'应(?:在|为|保证|确保)|拟(?:在|将|统一|使用)|'
    r'(?<![（(])(?:例如|比如|举例)|[（(][^）)\n]{0,30}(?:例如|比如|举例)[^）)\n]*(?:唯一|同一|相同)|'
    r'假设|假如|如果|或许|'
    r'\b(?:except|unless|only\s+within|conditional|may|usually|unconfirmed|unverified|'
    r'unknown|pending|expected|planned|should|must|requirement|goal|example|hypothetical|if)\b', re.I)


def _asserts_domain(quote, domain):
    clauses = re.split(r'[。；;\n]|(?<![0-9A-Za-z_])\.(?=\s|$)', quote)
    return any(domain in clause and _SHARED.search(clause) and _SHARED_SYSTEM.search(clause)
               for clause in clauses)


def _explicit_role_binding(quote, column, role):
    physical_name = r'(?<![a-z0-9_])' + re.escape(column) + r'(?![a-z0-9_])'
    if column == role:
        return bool(re.search(physical_name, quote, re.I))
    verb = r'(?:对应|表示|记录|引用|标识|存放|就是|为|是|\bis\b|\bcontains\b|\bholds\b)'
    if re.search(physical_name + r'[^。；;\n]{0,80}' + verb + r'[^。；;\n]{0,40}' + re.escape(role), quote, re.I):
        return True
    if re.search(re.escape(role) + r'[^。；;\n]{0,40}(?:对应|字段|列|为|是|\bis\b)[^。；;\n]{0,40}' + physical_name, quote, re.I):
        return True
    # Markdown data-dictionary table row: `| col | ... role ... |`
    for line in quote.splitlines():
        if '|' in line:
            cells = [cell.strip().strip('`') for cell in line.strip().strip('|').split('|')]
            if any(re.fullmatch(physical_name, cell, re.I) for cell in cells) and any(role in cell for cell in cells):
                return True
    return False


def explanation_claims(entity, mapping, table, applicable, cited):
    """Verify a proposed interpretation against original text and independent restrictions.

    A model supplies field binding and an exact quote, never a trusted marker.
    Unknown wording remains reviewable; it does not acquire identity authority.
    """
    from .identity_contract import _concerns_authored_key, _entry_domain_matches, _strip_neutral_schema_rows

    address = (mapping.source_id, mapping.schema_name, mapping.table)
    all_sections = {ref: section for group in applicable for ref, section in group.items()}
    common = set.intersection(*(set(group) for group in applicable)) if applicable else set()
    matching = [e for e in entity.identity_explanations
                if (e.source_id, e.schema_name, e.table) == address and e.key_columns == mapping.key_columns]
    issues, claims = [], []
    for proposed in matching:
        ref = proposed.evidence_ref
        section = all_sections.get(ref)
        reason = None
        if ref not in cited or ref not in common or section is None:
            reason = 'identity_explanation_reference_not_applicable'
        elif proposed.quote not in section['text']:
            reason = 'identity_explanation_quote_mismatch'
        elif (not entity.identity_domain or entity.identity_domain not in proposed.quote
                or len(proposed.key_roles) != len(mapping.key_columns)
                or len(set(proposed.key_roles)) != len(proposed.key_roles)
                or any(term not in proposed.quote for term in (*mapping.key_columns, *proposed.key_roles))):
            reason = 'identity_explanation_key_binding_incomplete'
        elif not all(_explicit_role_binding(proposed.quote, column, role)
                     for column, role in zip(mapping.key_columns, proposed.key_roles, strict=True)):
            reason = 'identity_explanation_key_roles_unverified'
        elif _LOCAL.search(proposed.quote):
            reason = 'identity_material_conflict'
        elif not _asserts_domain(proposed.quote, entity.identity_domain) or _QUALIFIED.search(proposed.quote):
            reason = 'identity_explanation_requires_semantic_review'
        elif not _version_verified(proposed.quote, proposed.version):
            reason = 'identity_explanation_version_unverified'
        if not reason:
            target_cols = set(mapping.key_columns)
            for other in all_sections.values():
                relevant = _concerns_authored_key(other, (*entity.key_names, *mapping.key_columns,
                                                          entity.identity_domain), table, target_columns=target_cols)
                cleaned = _strip_neutral_schema_rows(other['text'], table) if relevant else ''
                if relevant and _LOCAL.search(cleaned):
                    reason = 'identity_material_conflict'
                    break
                if relevant and _QUALIFIED.search(cleaned):
                    reason = 'identity_material_requires_semantic_review'
                    break
                for binding in other.get('identity_bindings', ()):
                    if (binding['table'] == f'{address[0]}:{address[1]}.{address[2]}'
                            and set(binding['key_columns']).intersection(mapping.key_columns)
                            and (binding.get('incomplete') or binding.get('scope') != 'shared'
                                 or not _entry_domain_matches(binding, entity.identity_domain)
                                 or binding['key_columns'] != mapping.key_columns)):
                        reason = 'identity_material_conflict'
                        break
                if reason:
                    break
        if reason:
            issues.append({'code': reason, 'evidence_ref': ref})
            continue
        claims.append({'evidence_ref': ref, 'document_id': section['doc_id'],
                       'document_revision': section['revision'], 'section_id': section['section_id'],
                       'quote': proposed.quote, 'quote_digest': digest(proposed.quote),
                       'domain': entity.identity_domain, 'key_columns': list(mapping.key_columns),
                       'key_roles': list(proposed.key_roles), 'version': proposed.version})
    # One positively interpreted paragraph cannot override another conflicting interpretation.
    return ([] if issues else claims), issues
