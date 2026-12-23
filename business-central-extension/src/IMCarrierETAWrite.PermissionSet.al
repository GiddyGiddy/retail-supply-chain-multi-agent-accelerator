permissionset 50009 "IM Carrier ETA Write"
{
    Assignable = true;
    Caption = 'IM Carrier ETA Write';

    // For the application that keeps the table current. It grants nothing on purchase documents.
    Permissions =
        tabledata "IM Carrier ETA" = RIMD,
        page "IM Carrier ETA API" = X;
}
