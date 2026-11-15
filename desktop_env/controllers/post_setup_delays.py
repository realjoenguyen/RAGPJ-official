"""Per-task post-setup settle delays.

Most tasks only need a few seconds after setup completes before the agent
starts acting. A subset ("heavy") open slow-loading content whose loading
screen is visually stable — specifically:

  - chrome tasks with a chrome_open_tabs step (blank white page while URL loads)
  - gimp tasks that launch GIMP with a file (static splash while image loads)
  - all multi_apps tasks (heterogeneous setups: VS Code, VLC+video, LibreOffice,
    Thunderbird, terminals, etc. — too varied to classify individually)

These tasks must use a flat fixed sleep (no adaptive settle) because the
dhash-stability check exits early on the stable loading screen, giving the
agent a screenshot before the content is ready. GIMP file launches get a
longer fixed delay because the canvas can remain a stable blank checkerboard
after the generic 60s heavy-task wait on saturated hosts.

All other tasks get adaptive settle (dhash polling; typical savings: 28–44 s).

Used by desktop_env.desktop_env.DesktopEnv to pick adaptive_settle_pre_sleep.
Overridden per-run by --adaptive_settle_setup False.
"""

HEAVY_POST_SETUP_DELAY_SEC = 60.0
GIMP_POST_SETUP_DELAY_SEC = 90.0
DEFAULT_POST_SETUP_DELAY_SEC = 60.0

# Tasks that must use flat fixed sleep (no adaptive settle). All others get
# adaptive dhash-polling settle. Keep sorted by app for easy diffing.
HEAVY_TASK_IDS = frozenset(
    {
        # chrome (chrome_open_tabs step — blank page while URL loads)
        "06fe7178-4491-4589-810f-2e2bc9502122",
        "0d8b7de3-e8de-4d86-b9fd-dd2dce58a217",
        "121ba48f-9e17-48ce-9bc6-a4fb17a7ebba",
        "1704f00f-79e6-43a7-961b-cedd3724d5fd",
        "2888b4e6-5b47-4b57-8bf5-c73827890774",
        "35253b65-1c19-4304-8aa4-6884b8218fc0",
        "368d9ba4-203c-40c1-9fa3-da2f1430ce63",
        "47543840-672a-467d-80df-8f7c3b9788c9",
        "59155008-fe71-45ec-8a8f-dc35497b6aa8",
        "6c4c23a1-42a4-43cc-9db1-2f86ff3738cc",
        "7a5a7856-f1b6-42a4-ade9-1ca81ca0f263",
        "7b6c7e24-c58a-49fc-a5bb-d57b80e5b4c3",
        "7f52cab9-535c-4835-ac8c-391ee64dc930",
        "82279c77-8fc6-46f6-9622-3ba96f61b477",
        "82bc8d6a-36eb-4d2d-8801-ef714fb1e55a",
        "9f3f70fc-5afc-4958-a7b7-3bb4fcb01805",
        "9f935cce-0a9f-435f-8007-817732bfc0a5",
        "a728a36e-8bf1-4bb6-9a03-ef039a5233f0",
        "a96b564e-dbe9-42c3-9ccf-b4498073438a",
        "b070486d-e161-459b-aa2b-ef442d973b92",
        "b4f95342-463e-4179-8c3f-193cd7241fb2",
        "b7895e80-f4d1-4648-bee0-4eb45a6f1fa8",
        "c1fa57f3-c3db-4596-8f09-020701085416",
        "cabb3bae-cccb-41bd-9f5d-0f3a9fecd825",
        "da46d875-6b82-4681-9284-653b0c7ae241",
        "e1e75309-3ddb-4d09-92ec-de869c928143",
        "f0b971a1-6831-4b9b-a50e-22a6e47f45ba",
        "f3b19d1e-2d48-44e9-b4e1-defcae1a0197",
        "f5d96daf-83a8-4c86-9686-bada31fc66ab",
        "f79439ad-3ee8-4f99-a518-0eb60e5652b0",
        "fc6d8143-9452-4171-9459-7f515143419a",
        # gimp (launch gimp with a file — static splash while image loads)
        "045bf3ff-9077-4b86-b483-a1040a949cff",
        "06ca5602-62ca-47f6-ad4f-da151cde54cc",
        "2a729ded-3296-423d-aec4-7dd55ed5fbb3",
        "2e6f678f-472d-4c55-99cc-8e7c5c402a71",
        "554785e9-4523-4e7a-b8e1-8016f565f56a",
        "58d3eeeb-e9d0-499f-962e-fd0db2a744d8",
        "72f83cdc-bf76-4531-9a1b-eb893a13f8aa",
        "734d6579-c07d-47a8-9ae2-13339795476b",
        "7767eef2-56a3-4cea-8c9f-48c070c7d65b",
        "77b8ab4d-994f-43ac-8930-8ca087d7c4b4",
        "7a4deb26-d57d-4ea9-9a73-630f66a7b568",
        "7b7617bd-57cc-468e-9c91-40c4ec2bcb3d",
        "8ea73f6f-9689-42ad-8c60-195bbf06a7ba",
        "a746add2-cab0-4740-ac36-c3769d9bfb46",
        "b148e375-fe0b-4bec-90e7-38632b0d73c2",
        "d16c99dc-2a1e-46f2-b350-d97c86c85c15",
        "d52d6308-ec58-42b7-a2c9-de80e4837b2b",
        "dbbf4b99-2253-4b10-9274-45f246af2466",
        "e2dd0213-26db-4349-abe5-d5667bfd725c",
        "f4aec372-4fb0-4df5-a52b-79e0e2a5d6ce",
        "f723c744-e62c-4ae6-98d1-750d3cd7d79d",
        # multi_apps (all tasks — too varied to classify individually)
        "00fa164e-2612-4439-992e-157d019a8436",
        "02ce9a50-7af2-47ed-8596-af0c230501f8",
        "09a37c51-e625-49f4-a514-20a773797a8a",
        "0c825995-5b70-4526-b663-113f4c999dd2",
        "0e5303d4-8820-42f6-b18d-daf7e633de21",
        "185f29bd-5da0-40a6-b69c-ba7f4e0324ef",
        "1f18aa87-af6f-41ef-9853-cdb8f32ebdea",
        "20236825-b5df-46e7-89bf-62e1d640a897",
        "227d2f97-562b-4ccb-ae47-a5ec9e142fbb",
        "22a4636f-8179-4357-8e87-d1743ece1f81",
        "236833a3-5704-47fc-888c-4f298f09f799",
        "2373b66a-092d-44cb-bfd7-82e86e7a3b4d",
        "26150609-0da3-4a7d-8868-0faf9c5f01bb",
        "26660ad1-6ebb-4f59-8cba-a8432dfe8d38",
        "2b9493d7-49b8-493a-a71b-56cd1f4d6908",
        "2c1ebcd7-9c6d-4c9a-afad-900e381ecd5e",
        "2c9fc0de-3ee7-45e1-a5df-c86206ad78b5",
        "2fe4b718-3bd7-46ec-bdce-b184f5653624",
        "337d318b-aa07-4f4f-b763-89d9a2dd013f",
        "36037439-2044-4b50-b9d1-875b5a332143",
        "3680a5ee-6870-426a-a997-eba929a0d25c",
        "3a93cae4-ad3e-403e-8c12-65303b271818",
        "3c8f201a-009d-4bbe-8b65-a6f8b35bb57f",
        "3e3fc409-bff3-4905-bf16-c968eee3f807",
        "3f05f3b9-29ba-4b6b-95aa-2204697ffc06",
        "415ef462-bed3-493a-ac36-ca8c6d23bf1b",
        "42d25c08-fb87-4927-8b65-93631280a26f",
        "42f4d1c7-4521-4161-b646-0a8934e36081",
        "46407397-a7d5-4c6b-92c6-dbe038b1457b",
        "47f7c0ce-a5fb-4100-a5e6-65cd0e7429e5",
        "48c46dc7-fe04-4505-ade7-723cba1aa6f6",
        "48d05431-6cd5-4e76-82eb-12b60d823f7d",
        "4c26e3f3-3a14-4d86-b44a-d3cedebbb487",
        "4e9f0faf-2ecc-4ae8-a804-28c9a75d1ddc",
        "510f64c8-9bcc-4be1-8d30-638705850618",
        "51f5801c-18b3-4f25-b0c3-02f85507a078",
        "58565672-7bfe-48ab-b828-db349231de6b",
        "5990457f-2adb-467b-a4af-5c857c92d762",
        "5bc63fb9-276a-4439-a7c1-9dc76401737f",
        "5df7b33a-9f77-4101-823e-02f863e1c1ae",
        "67890eb6-6ce5-4c00-9e3d-fb4972699b06",
        "68a25bd4-59c7-4f4d-975e-da0c8509c848",
        "69acbb55-d945-4927-a87b-8480e1a5bb7e",
        "6d72aad6-187a-4392-a4c4-ed87269c51cf",
        "6f4073b8-d8ea-4ade-8a18-c5d1d5d5aa9a",
        "716a6079-22da-47f1-ba73-c9d58f986a38",
        "74d5859f-ed66-4d3e-aa0e-93d7a592ce41",
        "778efd0a-153f-4842-9214-f05fc176b877",
        "788b3701-3ec9-4b67-b679-418bfa726c22",
        "78aed49a-a710-4321-a793-b611a7c5b56b",
        "7e287123-70ca-47b9-8521-47db09b69b14",
        "7f35355e-02a6-45b5-b140-f0be698bcf85",
        "7ff48d5b-2df2-49da-b500-a5150ffc7f18",
        "81c425f5-78f3-4771-afd6-3d2973825947",
        "82e3c869-49f6-4305-a7ce-f3e64a0618e7",
        "869de13e-bef9-4b91-ba51-f6708c40b096",
        "873cafdd-a581-47f6-8b33-b9696ddb7b05",
        "881deb30-9549-4583-a841-8270c65f2a17",
        "897e3b53-5d4d-444b-85cb-2cdc8a97d903",
        "8df7e444-8e06-4f93-8a1a-c5c974269d82",
        "8e116af7-7db7-4e35-a68b-b0939c066c78",
        "91190194-f406-4cd6-b3f9-c43fac942b22",
        "9219480b-3aed-47fc-8bac-d2cffc5849f7",
        "937087b6-f668-4ba6-9110-60682ee33441",
        "98e8e339-5f91-4ed2-b2b2-12647cb134f4",
        "9f3bb592-209d-43bc-bb47-d77d9df56504",
        "a0b9dc9c-fc07-4a88-8c5d-5e3ecad91bcb",
        "a503b07f-9119-456b-b75d-f5146737d24f",
        "a74b607e-6bb5-4ea8-8a7c-5d97c7bbcd2a",
        "a82b78bb-7fde-4cb3-94a4-035baf10bcf0",
        "aad10cd7-9337-4b62-b704-a857848cedf2",
        "acb0f96b-e27c-44d8-b55f-7cb76609dfcd",
        "aceb0368-56b8-4073-b70e-3dc9aee184e0",
        "b337d106-053f-4d37-8da0-7f9c4043a66b",
        "b5062e3e-641c-4e3a-907b-ac864d2e7652",
        "b52b40a5-ad70-4c53-b5b0-5650a8387052",
        "bb83cab4-e5c7-42c7-a67b-e46068032b86",
        "bc2b57f3-686d-4ec9-87ce-edf850b7e442",
        "c2751594-0cd5-4088-be1b-b5f2f9ec97c4",
        "c7c1e4c3-9e92-4eba-a4b8-689953975ea4",
        "c867c42d-a52d-4a24-8ae3-f75d256b5618",
        "ce2b64a2-ddc1-4f91-8c7d-a88be7121aac",
        "d1acdb87-bb67-4f30-84aa-990e56a09c92",
        "d68204bf-11c1-4b13-b48b-d303c73d4bf6",
        "d9b7c649-c975-4f53-88f5-940b29c47247",
        "da52d699-e8d2-4dc5-9191-a2199e0b6a9b",
        "da922383-bfa4-4cd3-bbad-6bebab3d7742",
        "dd60633f-2c72-42ba-8547-6f2c8cb0fdb0",
        "deec51c9-3b1e-4b9e-993c-4776f20e8bb2",
        "df67aebb-fb3a-44fd-b75b-51b6012df509",
        "e135df7c-7687-4ac0-a5f0-76b74438b53e",
        "e1fc0df3-c8b9-4ee7-864c-d0b590d3aa56",
        "e2392362-125e-4f76-a2ee-524b183a3412",
        "e8172110-ec08-421b-a6f5-842e6451911f",
        "eb303e01-261e-4972-8c07-c9b4e7a4922a",
        "ee9a3c83-f437-4879-8918-be5efbb9fac7",
        "f5c13cdd-205c-4719-a562-348ae5cd1d91",
        "f7dfbef3-7697-431c-883a-db8583a4e4f9",
        "f8369178-fafe-40c2-adc4-b9b08a125456",
        "f8cfa149-d1c1-4215-8dac-4a0932bad3c2",
        "f918266a-b3e0-4914-865d-4faa564f1aef",
    }
)


GIMP_HEAVY_TASK_IDS = frozenset(
    {
        "045bf3ff-9077-4b86-b483-a1040a949cff",
        "06ca5602-62ca-47f6-ad4f-da151cde54cc",
        "2a729ded-3296-423d-aec4-7dd55ed5fbb3",
        "2e6f678f-472d-4c55-99cc-8e7c5c402a71",
        "554785e9-4523-4e7a-b8e1-8016f565f56a",
        "58d3eeeb-e9d0-499f-962e-fd0db2a744d8",
        "72f83cdc-bf76-4531-9a1b-eb893a13f8aa",
        "734d6579-c07d-47a8-9ae2-13339795476b",
        "7767eef2-56a3-4cea-8c9f-48c070c7d65b",
        "77b8ab4d-994f-43ac-8930-8ca087d7c4b4",
        "7a4deb26-d57d-4ea9-9a73-630f66a7b568",
        "7b7617bd-57cc-468e-9c91-40c4ec2bcb3d",
        "8ea73f6f-9689-42ad-8c60-195bbf06a7ba",
        "a746add2-cab0-4740-ac36-c3769d9bfb46",
        "b148e375-fe0b-4bec-90e7-38632b0d73c2",
        "d16c99dc-2a1e-46f2-b350-d97c86c85c15",
        "d52d6308-ec58-42b7-a2c9-de80e4837b2b",
        "dbbf4b99-2253-4b10-9274-45f246af2466",
        "e2dd0213-26db-4349-abe5-d5667bfd725c",
        "f4aec372-4fb0-4df5-a52b-79e0e2a5d6ce",
        "f723c744-e62c-4ae6-98d1-750d3cd7d79d",
    }
)


def post_setup_delay_for(task_id: str) -> float:
    """Return the default post-setup settle delay (seconds) for a task id.

    Callers should still honor an explicit SETUP_POST_SETUP_DELAY env override.
    """
    if task_id in GIMP_HEAVY_TASK_IDS:
        return GIMP_POST_SETUP_DELAY_SEC
    if task_id in HEAVY_TASK_IDS:
        return HEAVY_POST_SETUP_DELAY_SEC
    return DEFAULT_POST_SETUP_DELAY_SEC
