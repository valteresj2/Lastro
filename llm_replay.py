"""
Respostas do extrator LLM para o teste com o Redpaper da IBM.

O ambiente de teste não tinha chave de API, então o papel de `llm(prompt) -> str`
foi cumprido pelo Claude respondendo aos prompts reais do pipeline, chunk a chunk.
As respostas passam pelo mesmo caminho de qualquer LLM: JSON -> validação contra
a fonte -> resolução de entidades. Chave = sha1(texto do chunk)[:8].
"""
import hashlib
import json


def E(name, type_, description="", evidence=""):
    return {"name": name, "type": type_, "description": description, "evidence": evidence}


def R(source, target, predicate, evidence, description="", confidence=0.9):
    return {"source": source, "target": target, "predicate": predicate,
            "description": description or evidence, "evidence": evidence, "confidence": confidence}


SCHEMA = {
    "entity_types": ["Person", "Organization", "Location", "Product", "Feature", "Concept", "Role",
                     "Publication", "DatabaseObject", "SQLStatement", "Command", "Function",
                     "SpecialRegister", "UserProfile", "SystemValue", "SpecialAuthority",
                     "FunctionUsageID"],
    "relation_types": ["authored", "works_at", "worked_at", "studied_at", "part_of", "located_in",
                       "feature_of", "introduced_in", "version_of", "describes", "shows", "uses",
                       "provides", "defines", "creates", "activates", "restricts", "grants",
                       "requires", "administers", "bypasses", "protects", "prevents", "has_value",
                       "is_a", "owned_by", "member_of", "applies_to", "reports_on", "partners_with",
                       "specializes_in", "covers", "can_access", "sees_masked", "calls", "includes",
                       "excludes", "develops", "depends_on", "augments"],
}

RCAC = "Row and Column Access Control"
RCAC_DESC = ("IBM i 7.2 feature of DB2 for i that restricts which rows a user may access in a table and "
             "which column values a user may see, through row permissions and column masks.")
PREFACE = {
    "entities": [
        E("Redpaper", "Publication", "IBM Redpaper publication about Row and Column Access Control in DB2 for i."),
        E(RCAC, "Feature", RCAC_DESC),
        E("IBM i 7.2", "Product", "Release of the IBM i operating system that introduced RCAC."),
        E("DB2 for i", "Product", "IBM relational database integrated in the IBM i operating system."),
        E("row permissions", "DatabaseObject", "Database objects that define row access rules for a table."),
        E("column masks", "DatabaseObject", "Database objects that control what value is returned for a column."),
    ],
    "relations": [
        R(RCAC, "DB2 for i", "feature_of",
          "the IBM i 7.2 feature of IBM DB2 for i Row and Column Access Control (RCAC)"),
        R(RCAC, "IBM i 7.2", "introduced_in",
          "the IBM i 7.2 feature of IBM DB2 for i Row and Column Access Control (RCAC)"),
        R("Redpaper", RCAC, "describes",
          "This IBM Redpaper publication provides information about the IBM i 7.2 feature"),
        R(RCAC, "row permissions", "uses",
          "implementing the row permissions and column masks in a relational database environment"),
        R(RCAC, "column masks", "uses",
          "implementing the row permissions and column masks in a relational database environment"),
    ],
}

AUTHORS = ["Jim Bainbridge", "Hernando Bedoya", "Rob Bestgen", "Mike Cain", "Dan Cruikshank",
           "Jim Denton", "Doug Mack", "Tom McKinley", "Kent Milligan"]


def _mask(mask, column, group):
    stmt = f"CREATE MASK BANK_SCHEMA.{mask} ON BANK_SCHEMA.CUSTOMERS AS C FOR COLUMN {column}"
    return [
        R(mask, column, "applies_to", stmt, f"Column mask {mask} masks column {column}."),
        R(column, "CUSTOMERS", "part_of", f"ON BANK_SCHEMA.CUSTOMERS AS C FOR COLUMN {column}",
          f"{column} is a column of table BANK_SCHEMA.CUSTOMERS."),
        R(mask, "VERIFY_GROUP_FOR_USER", "uses",
          f"VERIFY_GROUP_FOR_USER ( SESSION_USER , '{group}' ) = 1 THEN C . {column}",
          f"{mask} decides what to return by calling VERIFY_GROUP_FOR_USER.", 0.8),
    ]


RESPONSES = {
    "cd79427b": {"entities": [
        E("separation of duties", "Concept", "Dividing administrative functions across individuals."),
        E("row permissions", "DatabaseObject", "Database objects that define row access rules.")],
        "relations": []},
    "3a9669dd": {"entities": [E(a, "Person", "Author listed on the cover of the Redpaper.") for a in AUTHORS]
                 + [E("Redpaper", "Publication", "IBM Redpaper publication.")],
                 "relations": [R(a, "Redpaper", "authored",
                                 "Jim Bainbridge Hernando Bedoya Rob Bestgen Mike Cain Dan Cruikshank",
                                 f"{a} is listed as an author on the cover.", 0.7) for a in AUTHORS]},
    "3862d450": {"entities": [E("IBM Systems Lab Services and Training", "Organization")], "relations": []},
    "fdf7d1e6": {"entities": [E("DB2 for i Center of Excellence", "Organization")], "relations": []},
    "2f0f75ee": {"entities": [
        E("IBM", "Organization", "Vendor of DB2 for i and IBM i."),
        E("DB2 for i", "Product", "IBM relational database for the IBM i platform."),
        E("DB2 for i Center of Excellence", "Organization",
          "IBM team (CoE) of DB2 for i experts offering consulting, skills transfer and services."),
        E("DB2 Web Query", "Product", "IBM business intelligence and reporting product for DB2 for i.")],
        "relations": [
            R("DB2 for i Center of Excellence", "DB2 for i", "specializes_in",
              "the experts in IBM DB2 for i. The DB2 for i Center of Excellence (CoE) can help you achieve"),
            R("DB2 for i Center of Excellence", "DB2 Web Query", "covers",
              "Global CoE engagements cover topics including", confidence=0.7)]},
    "907ebb97": PREFACE,
    "b529a120": {"entities": [
        E("Jim Bainbridge", "Person", "Senior DB2 consultant on the DB2 for i Center of Excellence team."),
        E("DB2 for i Center of Excellence", "Organization", "IBM team that produced the paper."),
        E("International Technical Support Organization", "Organization",
          "IBM organization (ITSO) in Rochester, Minnesota that publishes Redbooks."),
        E("IBM Lab Services and Training", "Organization", "IBM organization hosting the Center of Excellence."),
        E("IBM Rochester Development Lab", "Organization", "IBM lab where Jim Bainbridge began his career."),
        E("DB2 Web Query", "Product", "IBM DB2 Web Query for i."),
        E("Rochester", "Location", "Rochester, Minnesota, US.")],
        "relations": [
            R("Jim Bainbridge", "DB2 for i Center of Excellence", "works_at",
              "Jim Bainbridge is a senior DB2 consultant on the DB2 for i Center of Excellence team"),
            R("DB2 for i Center of Excellence", "IBM Lab Services and Training", "part_of",
              "the DB2 for i Center of Excellence team in the IBM Lab Services and Training organization"),
            R("Jim Bainbridge", "IBM Rochester Development Lab", "worked_at",
              "Jim began his career with IBM 30 years ago in the IBM Rochester Development Lab"),
            R("DB2 for i Center of Excellence", "International Technical Support Organization", "partners_with",
              "produced by the IBM DB2 for i Center of Excellence team in partnership with the International "
              "Technical Support Organization (ITSO)"),
            R("International Technical Support Organization", "Rochester", "located_in",
              "International Technical Support Organization (ITSO), Rochester, Minnesota US"),
            R("Jim Bainbridge", "DB2 Web Query", "specializes_in",
              "His primary role is training and implementation services for IBM DB2 Web Query for i")]},
    "2fd8b069": {"entities": [
        E("Hernando Bedoya", "Person", "Senior IT Specialist at STG Lab Services and Training, Rochester."),
        E("STG Lab Services", "Organization", "IBM STG Lab Services and Training."),
        E("ITSO", "Organization", "International Technical Support Organization."),
        E("IBM Colombia", "Organization", "IBM subsidiary in Colombia."),
        E("EAFIT", "Organization", "University in Colombia."),
        E("Rochester", "Location", "Rochester, Minnesota."),
        E("Colombia", "Location"),
        E("IBM Redbooks", "Publication", "IBM technical publications."),
        E("DB2 for i", "Product")],
        "relations": [
            R("Hernando Bedoya", "STG Lab Services", "works_at",
              "Hernando Bedoya is a Senior IT Specialist at STG Lab Services and Training in Rochester, Minnesota"),
            R("STG Lab Services", "Rochester", "located_in",
              "STG Lab Services and Training in Rochester, Minnesota"),
            R("Hernando Bedoya", "ITSO", "worked_at",
              "he worked in the ITSO for nine years writing multiple IBM Redbooks publications"),
            R("Hernando Bedoya", "IBM Redbooks", "authored",
              "he worked in the ITSO for nine years writing multiple IBM Redbooks publications"),
            R("Hernando Bedoya", "IBM Colombia", "worked_at",
              "He also worked for IBM Colombia as an IBM AS/400 IT Specialist"),
            R("Hernando Bedoya", "EAFIT", "studied_at", "degree in Computer Science from EAFIT, Colombia"),
            R("EAFIT", "Colombia", "located_in", "degree in Computer Science from EAFIT, Colombia"),
            R("Hernando Bedoya", "DB2 for i", "specializes_in",
              "teaches IBM classes worldwide in all areas of DB2 for i")]},
    "05b3ed2c": {"entities": [
        E("Identity Theft Resource Center", "Organization", "Organization that tracks data breaches."),
        E("Ponemon Institute", "Organization", "Research institute that studies the cost of data breaches."),
        E("data breaches", "Concept",
          "Almost 5000 occurred since 2005, exposing over 600 million records; average cost rose 15% in 2013."),
        E("DB2 for i", "Product")],
        "relations": [
            R("Identity Theft Resource Center", "data breaches", "reports_on",
              "reports that almost 5000 data breaches have occurred since 2005, exposing over 600 million "
              "records of data"),
            R("Ponemon Institute", "data breaches", "reports_on",
              "revealed that the average cost of a data breach increased in 2013 by 15% globally")]},
    "1ce04e0a": {"entities": [
        E("security policy", "Concept",
          "Defines acceptable practices for using, accessing and storing information; should address "
          "confidentiality, integrity and availability."),
        E("information assets", "Concept", "Company data and information that must be secured."),
        E("security assessments", "Concept", "Reviews of how a system is defined and how data is accessed.")],
        "relations": [
            R("security policy", "information assets", "protects",
              "two fundamental steps in securing information assets that must be described", confidence=0.7),
            R("security assessments", "security policy", "depends_on",
              "they cannot determine the level of security without a security policy")]},
    "0c08e4f0": {"entities": [
        E("resource security", "Concept",
          "Controls over who has access to which information resources; the second security fundamental."),
        E("security policy", "Concept"),
        E("data breaches", "Concept"),
        E("information assets", "Concept")],
        "relations": [
            R("resource security", "data breaches", "prevents",
              "resource security prevents data breaches from both internal and external intrusions"),
            R("resource security", "security policy", "depends_on",
              "Resource security controls are closely tied to the part of the security policy that defines "
              "who should have access")]},
    "6de51480": {"entities": [
        E("IBM i", "Product", "IBM operating system; many clients rely on its default security settings."),
        E("DB2 for i", "Product"),
        E("QCRTAUT", "SystemValue", "Create default public authority system value; its default is *CHANGE."),
        E("*CHANGE", "SpecialAuthority", "Default public authority value."),
        E("menu-based security", "Concept",
          "Traditional approach of protecting data through application menu options; ineffective because "
          "other interfaces bypass the menus.")],
        "relations": [
            R("QCRTAUT", "*CHANGE", "has_value",
              "the default setting for the Create default public authority (QCRTAUT) system value is *CHANGE"),
            R("IBM i", "menu-based security", "uses",
              "IBM i applications have employed menu-based security to counteract this default configuration")]},
    "748ff00a": {"entities": [
        E("object-level security", "Concept",
          "All-or-nothing access control at object level; gives access to row and column values beyond "
          "what a task requires.")],
        "relations": []},
    "ecf37050": {"entities": [
        E("IBM i", "Product"),
        E("SQL views", "DatabaseObject", "Views used to limit access to a subset of the data in a table."),
        E("object-level security", "Concept"),
        E("application logic", "Concept", "Access rules coded in the application; easy to bypass."),
        E("Open Database Connectivity", "Product", "ODBC data access interface provided by IBM i."),
        E("System i Navigator", "Product", "Data access and administration interface provided by IBM i."),
        E("*ALLOBJ", "SpecialAuthority", "Special authority that gives access to all objects.")],
        "relations": [
            R("SQL views", "object-level security", "augments",
              "augmenting the all-or-nothing object-level security with SQL views (or logical files) and "
              "application logic"),
            R("Open Database Connectivity", "IBM i", "part_of",
              "provided by the IBM i operating system, such as Open Database Connectivity (ODBC) and System i "
              "Navigator"),
            R("System i Navigator", "IBM i", "part_of",
              "provided by the IBM i operating system, such as Open Database Connectivity (ODBC) and System i "
              "Navigator"),
            R("Open Database Connectivity", "application logic", "bypasses",
              "application-based logic is easy to bypass with all of the different data access interfaces",
              confidence=0.7),
            R("*ALLOBJ", "SQL views", "bypasses",
              "easily bypass the security controls that are built into an SQL view")]},
    "9f839240": {"entities": [E("*ALLOBJ", "SpecialAuthority"), E("Application Logic", "Concept")],
                 "relations": []},
    "a3e7b8e9": {"entities": [
        E("WRKFCNUSG", "Command", "Work Function Usage CL command."),
        E("CHGFCNUSG", "Command", "Change Function Usage CL command."),
        E("DSPFCNUSG", "Command", "Display Function Usage CL command."),
        E("function usage IDs", "Concept", "Identifiers that control which users may use a system function."),
        E("QIBM_DB_SECADM", "FunctionUsageID"),
        E("HBEDOYA", "UserProfile", "Example user granted authority to administer RCAC rules."),
        E("RCAC", "Feature")],
        "relations": [
            R(c, "function usage IDs", "administers",
              "The following CL commands can be used to work with, display, or change function usage IDs")
            for c in ("WRKFCNUSG", "CHGFCNUSG", "DSPFCNUSG")] + [
            R("CHGFCNUSG", "QIBM_DB_SECADM", "grants",
              "CHGFCNUSG FCNID(QIBM_DB_SECADM) USER(HBEDOYA) USAGE(*ALLOWED)"),
            R("HBEDOYA", "RCAC", "administers",
              "granting authorization to user HBEDOYA to administer and manage RCAC rules")]},
    "82a1864c": {"entities": [
        E("FUNCTION_USAGE", "DatabaseObject", "View that contains function usage configuration details."),
        E("Table 2-1", "Table")],
        "relations": [
            R("Table 2-1", "FUNCTION_USAGE", "describes",
              "Table 2-1 describes the columns in the FUNCTION_USAGE view")]},
    "b275562d": {"entities": [
        E("RCAC", "Feature"), E("QIBM_DB_SECADM", "FunctionUsageID"),
        E("FUNCTION_USAGE", "DatabaseObject")],
        "relations": [
            R("QIBM_DB_SECADM", "RCAC", "administers",
              "Query to determine who has authority to define and manage RCAC", confidence=0.6)]},
    "a357aff2": {"entities": [
        E("Separation of duties", "Concept",
          "Divides administrative functions across individuals so that no single user has unlimited authority."),
        E("fraudulent activities", "Concept"),
        E("*ALLOBJ", "SpecialAuthority", "Unlimited authority over all objects."),
        E("IBM i", "Product"), E("IBM i 7.2", "Product"),
        E("Theresa", "Person", "Example security administrator."),
        E("*USE", "SpecialAuthority"), E("*OBJMGT", "SpecialAuthority"),
        E("PAYROLL", "DatabaseObject", "Example table."),
        E("QIBM_DB_SECADM", "FunctionUsageID",
          "Function usage that grants and revokes authorities and changes ownership without giving access "
          "to the object or its data."),
        E("*SECADM", "SpecialAuthority", "Special authority required to grant QIBM_DB_SECADM.")],
        "relations": [
            R("Separation of duties", "fraudulent activities", "prevents",
              "Separation of duties is commonly used to prevent fraudulent activities or errors by a single person"),
            R("Separation of duties", "*ALLOBJ", "restricts",
              "one user does not possess unlimited authority, such as with the *ALLOBJ authority", confidence=0.7),
            R("QIBM_DB_SECADM", "IBM i 7.2", "introduced_in",
              "In IBM i 7.2, the QIBM_DB_SECADM function usage grants authorities, revokes authorities"),
            R("*SECADM", "QIBM_DB_SECADM", "grants",
              "QIBM_DB_SECADM function usage can be granted only by a user with *SECADM special authority"),
            R("Theresa", "PAYROLL", "can_access",
              "This requirement allowed Theresa to access the data in the PAYROLL table"),
            R("*USE", "PAYROLL", "applies_to", "to grant *USE privileges to the PAYROLL table"),
            R("IBM i 7.2", "IBM i", "version_of", "Before release IBM i 7.2", confidence=0.7)]},
    "55990abe": {"entities": [
        E("QIBM_DB_SECADM", "FunctionUsageID", "Function usage responsible for administering RCAC."),
        E("RCAC", "Feature", RCAC_DESC),
        E("RCAC administrator", "Role",
          "Holds QIBM_DB_SECADM and no other data privileges; deploys and maintains RCAC constructs.")],
        "relations": [
            R("QIBM_DB_SECADM", "RCAC", "administers",
              "QIBM_DB_SECADM also is responsible for administering RCAC"),
            R("RCAC administrator", "QIBM_DB_SECADM", "requires",
              "the RCAC administrator has the QIBM_DB_SECADM function usage ID, but absolutely no other data "
              "privileges"),
            R("RCAC administrator", "RCAC", "administers",
              "the RCAC administrator can deploy and maintain the RCAC constructs")]},
    "df51f9f2": {"entities": [
        E("CREATE PERMISSION", "SQLStatement", "SQL statement that defines and enables or disables row access rules."),
        E("row access rules", "Concept"),
        E("Figure 3-1", "Figure")],
        "relations": [
            R("CREATE PERMISSION", "row access rules", "defines",
              "is used to define and initially enable or disable the row access rules"),
            R("Figure 3-1", "CREATE PERMISSION", "shows",
              "The SQL CREATE PERMISSION statement that is shown in Figure 3-1")]},
    "2ecf7b94": {"entities": [E("CREATE PERMISSION", "SQLStatement"), E("row permission", "DatabaseObject")],
                 "relations": []},
    "a8565145": {"entities": [
        E("column mask", "DatabaseObject",
          "Database object that manifests a column value access control rule for a specific column in a "
          "specific table."),
        E("database object", "Concept"),
        E("CASE expression", "Concept", "SQL expression a column mask uses to decide what value is shown.")],
        "relations": [
            R("column mask", "database object", "is_a",
              "A column mask is a database object that manifests a column value access control rule"),
            R("column mask", "CASE expression", "uses",
              "It uses a CASE expression that describes what you see when you access the column")]},
    "541ae762": {"entities": [
        E("Figure 3-5", "Figure"),
        E("special register", "Concept", "Register whose value identifies the user of the current session."),
        E("USER", "SpecialRegister", "Special register that excludes any adopted authority."),
        E("CURRENT USER", "SpecialRegister", "Special register that includes any adopted authority."),
        E("ALICE", "UserProfile", "Example user profile."), E("JOE", "UserProfile", "Example user profile."),
        E("proc1", "DatabaseObject", "Example SQL procedure owned by JOE that adopts its owner's authority."),
        E("adopted authority", "Concept", "Authority of a program's owner used while the program runs.")],
        "relations": [
            R("ALICE", "proc1", "calls", "ALICE calls an SQL procedure that is named proc1"),
            R("proc1", "JOE", "owned_by", "which is owned by user profile JOE"),
            R("USER", "adopted authority", "excludes",
              "the special register USER still contains the value of ALICE because it excludes any adopted authority"),
            R("CURRENT USER", "adopted authority", "includes",
              "The special register CURRENT USER contains the value of JOE because it includes any adopted authority"),
            R("USER", "special register", "is_a", "the special register USER still contains the value of ALICE"),
            R("CURRENT USER", "special register", "is_a",
              "The special register CURRENT USER contains the value of JOE"),
            R("Figure 3-5", "adopted authority", "shows",
              "Figure 3-5 shows the difference in the special register values when an adopted authority is used")]},
    "2a5ada12": {"entities": [E("ALICE", "UserProfile"), E("JOE", "UserProfile"), E("proc1", "DatabaseObject"),
                              E("CURRENT USER", "SpecialRegister"), E("*OWNER", "SpecialAuthority")],
                 "relations": []},
    "71724a63": {"entities": [
        E("Built-in global variables", "Concept",
          "Nine read-only variables maintained by the system, used in SQL statements to retrieve scalar "
          "values such as attributes of the database connection."),
        E("DB2 for i", "Product"), E("RCAC", "Feature")],
        "relations": [
            R("DB2 for i", "Built-in global variables", "provides",
              "IBM DB2 for i supports nine different built-in global variables that are read only and "
              "maintained by the system"),
            R("RCAC", "Built-in global variables", "uses",
              "These global variables can be used to identify attributes of the database connection and used "
              "as part of the RCAC logic")]},
    "d1a98ad4": {"entities": [
        E("VERIFY_GROUP_FOR_USER", "Function",
          "Function added in IBM i 7.2 that returns 1 if a special register value is in a list of user or "
          "group profiles, otherwise 0."),
        E("IBM i 7.2", "Product"), E("RCAC", "Feature"),
        E("special registers", "Concept"),
        E("SESSION_USER", "SpecialRegister"), E("CURRENT_USER", "SpecialRegister"),
        E("MGR", "UserProfile", "Example group profile."), E("JANE", "UserProfile", "Example user profile.")],
        "relations": [
            R("VERIFY_GROUP_FOR_USER", "IBM i 7.2", "introduced_in",
              "The VERIFY_GROUP_FOR_USER function was added in IBM i 7.2"),
            R("VERIFY_GROUP_FOR_USER", "RCAC", "applies_to",
              "it is primarily intended for use with RCAC permissions and masks"),
            R("VERIFY_GROUP_FOR_USER", "special registers", "requires",
              "The first parameter must be one of these three special registers: SESSION_USER, USER, or CURRENT_USER"),
            R("SESSION_USER", "special registers", "is_a",
              "one of these three special registers: SESSION_USER, USER, or CURRENT_USER"),
            R("CURRENT_USER", "special registers", "is_a",
              "one of these three special registers: SESSION_USER, USER, or CURRENT_USER"),
            R("JANE", "MGR", "member_of", "The user profile JANE specifies a group profile of MGR")]},
    "976c6d2f": {"entities": [
        E("VERIFY_GROUP_FOR_USER", "Function"),
        E("TAX_ID", "DatabaseObject", "Column of EMPLOYEES holding the tax identification number."),
        E("DATE_OF_BIRTH", "DatabaseObject", "Column of EMPLOYEES."),
        E("EMPLOYEES", "DatabaseObject", "Example table in HR_SCHEMA."),
        E("Human Resources", "Role", "Can see the unmasked TAX_ID of employees."),
        E("Managers", "Role", "See TAX_ID with the first five characters masked."),
        E("column mask", "DatabaseObject")],
        "relations": [
            R("Human Resources", "TAX_ID", "can_access",
              "Human Resources can see the unmasked TAX_ID of the employees"),
            R("Managers", "TAX_ID", "sees_masked",
              "Managers see a masked version of TAX_ID with the first five characters replaced with the X character"),
            R("DATE_OF_BIRTH", "EMPLOYEES", "part_of", "THEN EMPLOYEES . DATE_OF_BIRTH"),
            R("column mask", "TAX_ID", "applies_to",
              "The other column to mask in this example is the TAX_ID information"),
            R("column mask", "VERIFY_GROUP_FOR_USER", "uses",
              "RETURN CASE WHEN VERIFY_GROUP_FOR_USER ( SESSION_USER , 'HR', 'EMP' ) = 1", confidence=0.7)]},
    "3d1e6150": {"entities": [
        E("CREATE MASK", "SQLStatement", "SQL statement that creates a column mask."),
        E("MASK_TAX_ID_ON_EMPLOYEES", "DatabaseObject", "Column mask on EMPLOYEES.TAX_ID in HR_SCHEMA."),
        E("HR_SCHEMA", "DatabaseObject", "Example schema."),
        E("EMPLOYEES", "DatabaseObject"), E("TAX_ID", "DatabaseObject"),
        E("VERIFY_GROUP_FOR_USER", "Function"), E("Figure 3-10", "Figure")],
        "relations": [
            R("MASK_TAX_ID_ON_EMPLOYEES", "TAX_ID", "applies_to",
              "CREATE MASK HR_SCHEMA.MASK_TAX_ID_ON_EMPLOYEES ON HR_SCHEMA.EMPLOYEES AS EMPLOYEES FOR COLUMN TAX_ID"),
            R("MASK_TAX_ID_ON_EMPLOYEES", "HR_SCHEMA", "part_of",
              "CREATE MASK HR_SCHEMA.MASK_TAX_ID_ON_EMPLOYEES"),
            R("CREATE MASK", "MASK_TAX_ID_ON_EMPLOYEES", "creates",
              "CREATE MASK HR_SCHEMA.MASK_TAX_ID_ON_EMPLOYEES"),
            R("EMPLOYEES", "HR_SCHEMA", "part_of", "ON HR_SCHEMA.EMPLOYEES AS EMPLOYEES"),
            R("TAX_ID", "EMPLOYEES", "part_of", "THEN EMPLOYEES . TAX_ID"),
            R("MASK_TAX_ID_ON_EMPLOYEES", "VERIFY_GROUP_FOR_USER", "uses",
              "RETURN CASE WHEN VERIFY_GROUP_FOR_USER ( SESSION_USER , 'HR' ) = 1", confidence=0.8),
            R("Figure 3-10", "HR_SCHEMA", "shows",
              "Figure 3-10 shows the masks that are created in the HR_SCHEMA")]},
    "703b6b71": {"entities": [E("System i Navigator", "Product"), E("Column masks", "DatabaseObject"),
                              E("EMPLOYEES", "DatabaseObject"), E("HR_SCHEMA", "DatabaseObject")],
                 "relations": []},
    "4c9973ff": {"entities": [
        E("RCAC", "Feature"), E("row permission", "DatabaseObject"), E("column masks", "DatabaseObject"),
        E("EMPLOYEES", "DatabaseObject"), E("HR_SCHEMA", "DatabaseObject"),
        E("ALTER TABLE", "SQLStatement", "SQL statement used to activate row and column access control on a table."),
        E("System i Navigator", "Product"), E("Figure 3-11", "Figure")],
        "relations": [
            R("ALTER TABLE", "RCAC", "activates",
              "ALTER TABLE HR_SCHEMA.EMPLOYEES ACTIVATE ROW ACCESS CONTROL ACTIVATE COLUMN ACCESS CONTROL"),
            R("RCAC", "EMPLOYEES", "applies_to", "Activating RCAC on the EMPLOYEES table"),
            R("EMPLOYEES", "HR_SCHEMA", "part_of", "ALTER TABLE HR_SCHEMA.EMPLOYEES"),
            R("RCAC", "row permission", "uses",
              "Now that you have created the row permission and the two column masks, RCAC must be activated"),
            R("RCAC", "column masks", "uses",
              "Now that you have created the row permission and the two column masks, RCAC must be activated"),
            R("Figure 3-11", "EMPLOYEES", "shows",
              "Look at the definition of the EMPLOYEE table, as shown in Figure 3-11")]},
    "49e8f29f": {"entities": [E("EMPLOYEES", "DatabaseObject"), E("HR_SCHEMA", "DatabaseObject"),
                              E("System i Navigator", "Product"), E("Column Masks", "DatabaseObject"),
                              E("Row Permissions", "DatabaseObject")],
                 "relations": []},
    "97e49c3f": {"entities": [
        E("Figure 4-68", "Figure"),
        E("Visual Explain", "Product", "Tool that shows how an SQL statement is implemented."),
        E("RCAC", "Feature"), E("row permission", "DatabaseObject"),
        E("WHERE clause", "Concept")],
        "relations": [
            R("Figure 4-68", "Visual Explain", "shows",
              "Figure 4-68 shows the Visual Explain of the same SQL statement, but with RCAC enabled"),
            R("row permission", "WHERE clause", "part_of",
              "the row permission rule becomes part of the WHERE clause")]},
    "121fae67": {"entities": [E("Visual Explain", "Product"), E("RCAC", "Feature"),
                              E("CUSTOMERS", "DatabaseObject")], "relations": []},
    "c9128c50": {"entities": [
        E("Optimizer", "Product", "DB2 for i query optimizer; advises indexes."),
        E("index advice", "Concept"), E("RCAC", "Feature"), E("Figure 4-69", "Figure")],
        "relations": [
            R("Optimizer", "index advice", "provides",
              "the advised indexes that are provided by the Optimizer", confidence=0.7),
            R("Figure 4-69", "index advice", "shows",
              "Figure 4-69 shows the index advice for the SQL statement without RCAC enabled")]},
    "873fbbe1": {"entities": [E("RCAC", "Feature"), E("ACCOUNTS", "DatabaseObject")], "relations": []},
    "d8a5e4b6": {"entities": [
        E("CREATE MASK", "SQLStatement"), E("ALTER TABLE", "SQLStatement"),
        E("BANK_SCHEMA", "DatabaseObject", "Example schema of the banking scenario."),
        E("CUSTOMERS", "DatabaseObject", "Example table in BANK_SCHEMA."),
        E("QSYS2", "DatabaseObject", "System schema that holds VERIFY_GROUP_FOR_USER and SUBSTR."),
        E("VERIFY_GROUP_FOR_USER", "Function"),
        E("CUSTOMER_TAX_ID", "DatabaseObject", "Column of CUSTOMERS."),
    ] + [E(m, "DatabaseObject", f"Column mask on CUSTOMERS.{c}.") for m, c in [
        ("MASK_DRIVERS_LICENSE_ON_CUSTOMERS", "CUSTOMER_DRIVERS_LICENSE_NUMBER"),
        ("MASK_LOGIN_ID_ON_CUSTOMERS", "CUSTOMER_LOGIN_ID"),
        ("MASK_SECURITY_QUESTION_ON_CUSTOMERS", "CUSTOMER_SECURITY_QUESTION"),
        ("MASK_SECURITY_QUESTION_ANSWER_ON_CUSTOMERS", "CUSTOMER_SECURITY_QUESTION_ANSWER")]
    ] + [E(c, "DatabaseObject", "Column of CUSTOMERS.") for c in [
        "CUSTOMER_DRIVERS_LICENSE_NUMBER", "CUSTOMER_LOGIN_ID", "CUSTOMER_SECURITY_QUESTION",
        "CUSTOMER_SECURITY_QUESTION_ANSWER"]],
        "relations":
            _mask("MASK_DRIVERS_LICENSE_ON_CUSTOMERS", "CUSTOMER_DRIVERS_LICENSE_NUMBER", "ADMIN")
            + _mask("MASK_LOGIN_ID_ON_CUSTOMERS", "CUSTOMER_LOGIN_ID", "ADMIN")
            + _mask("MASK_SECURITY_QUESTION_ON_CUSTOMERS", "CUSTOMER_SECURITY_QUESTION", "ADMIN")
            + _mask("MASK_SECURITY_QUESTION_ANSWER_ON_CUSTOMERS", "CUSTOMER_SECURITY_QUESTION_ANSWER", "ADMIN")
            + [R("CUSTOMERS", "BANK_SCHEMA", "part_of",
                 "ALTER TABLE BANK_SCHEMA.CUSTOMERS ACTIVATE ROW ACCESS CONTROL"),
               R("VERIFY_GROUP_FOR_USER", "QSYS2", "part_of",
                 "QSYS2 . VERIFY_GROUP_FOR_USER ( SESSION_USER , 'TELLER' ) = 1"),
               R("ALTER TABLE", "CUSTOMERS", "applies_to",
                 "ALTER TABLE BANK_SCHEMA.CUSTOMERS ACTIVATE ROW ACCESS CONTROL ACTIVATE COLUMN ACCESS CONTROL")]},
    "68fcb124": {"entities": PREFACE["entities"] + [E("separation of duties", "Concept")],
                 "relations": PREFACE["relations"]},
    "d4f8abeb": {"entities": [
        E("IBM Redbooks", "Publication", "Technical publications developed by the IBM ITSO."),
        E("International Technical Support Organization", "Organization"),
        E("IBM", "Organization")],
        "relations": [
            R("International Technical Support Organization", "IBM Redbooks", "develops",
              "IBM Redbooks are developed by the IBM International Technical Support Organization"),
            R("International Technical Support Organization", "IBM", "part_of",
              "IBM Redbooks are developed by the IBM International Technical Support Organization",
              confidence=0.7)]},
}


class ReplayLLM:
    """Função llm(prompt) -> str que devolve as respostas acima. Conta acertos e faltas."""

    def __init__(self):
        self.hits, self.misses = 0, []

    def __call__(self, prompt: str) -> str:
        if prompt.startswith("A partir dos trechos"):
            return json.dumps(SCHEMA)
        text = prompt.split('Trecho:\n"""', 1)[1].rsplit('"""', 1)[0]
        key = hashlib.sha1(text.encode()).hexdigest()[:8]
        if key in RESPONSES:
            self.hits += 1
            return json.dumps(RESPONSES[key])
        self.misses.append((key, text[:60]))
        return '{"entities": [], "relations": []}'
