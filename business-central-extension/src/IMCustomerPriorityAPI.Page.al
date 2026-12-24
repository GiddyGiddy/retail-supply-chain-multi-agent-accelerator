page 50011 "IM Customer Priority API"
{
    PageType = API;
    APIPublisher = 'inventarmind';
    APIGroup = 'planning';
    APIVersion = 'v1.0';
    EntityCaption = 'Customer Priority';
    EntitySetCaption = 'Customer Priorities';
    EntityName = 'customerPriority';
    EntitySetName = 'customerPriorities';
    ODataKeyFields = SystemId;
    SourceTable = Customer;
    // Only customers with a priority set; no names, addresses or contact details are exposed.
    SourceTableView = where(Priority = filter(<> 0));
    Editable = false;
    InsertAllowed = false;
    ModifyAllowed = false;
    DeleteAllowed = false;
    Extensible = false;

    layout
    {
        area(Content)
        {
            repeater(Group)
            {
                field(id; Rec.SystemId)
                {
                    Caption = 'Id';
                }
                field(customerNumber; Rec."No.")
                {
                    Caption = 'Customer Number';
                }
                field(priority; Rec.Priority)
                {
                    Caption = 'Priority';
                }
            }
        }
    }
}
